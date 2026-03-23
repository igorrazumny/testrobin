"""TestRobin Element Grounding Engine — learned selectors + vision fallback (TR-203)."""

import json
import logging
import os
import re
import time
from pathlib import Path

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

# Learned selectors stored as JSON file (simple, no DB dependency)
GROUNDING_CACHE_PATH = Path(os.getenv(
    "TESTROBIN_GROUNDING_CACHE", "data/grounding_cache.json"
))

# In-memory cache (loaded from disk on first access)
_selector_cache: dict | None = None


def _load_cache() -> dict:
    """Load selector cache from disk."""
    global _selector_cache
    if _selector_cache is not None:
        return _selector_cache

    if GROUNDING_CACHE_PATH.exists():
        try:
            _selector_cache = json.loads(GROUNDING_CACHE_PATH.read_text())
        except Exception as e:
            logger.warning("Failed to load grounding cache: %s", e)
            _selector_cache = {}
    else:
        _selector_cache = {}
    return _selector_cache


def _save_cache():
    """Persist selector cache to disk."""
    if _selector_cache is None:
        return
    try:
        GROUNDING_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        GROUNDING_CACHE_PATH.write_text(json.dumps(_selector_cache, indent=2))
    except Exception as e:
        logger.warning("Failed to save grounding cache: %s", e)


def _cache_key(app_url: str, target: str) -> str:
    """Generate cache key from app URL origin + target description."""
    # Use origin (scheme + host) to group selectors per application
    origin = _extract_origin(app_url)
    normalized_target = target.strip().lower()
    return f"{origin}::{normalized_target}"


def _extract_origin(url: str) -> str:
    """Extract origin from URL (e.g., 'https://pkm.emerson.com')."""
    match = re.match(r"(https?://[^/]+)", url)
    return match.group(1) if match else url


# --- Selector Learning ---


def learn_selector(app_url: str, target: str, selector: str,
                   strategy: str, confidence: float = 1.0) -> dict:
    """Store a successful selector for future use."""
    cache = _load_cache()
    key = _cache_key(app_url, target)

    entry = {
        "selector": selector,
        "strategy": strategy,
        "confidence": confidence,
        "successes": 1,
        "failures": 0,
        "last_used": time.time(),
        "app_url": app_url,
    }

    if key in cache:
        existing = cache[key]
        if existing["selector"] == selector:
            # Same selector — increment success count
            existing["successes"] += 1
            existing["confidence"] = min(1.0, existing["confidence"] + 0.05)
            existing["last_used"] = time.time()
            entry = existing
        else:
            # Different selector — replace if new one seems better
            if confidence >= existing["confidence"]:
                cache[key] = entry
            else:
                entry = existing
    else:
        cache[key] = entry

    _save_cache()
    return entry


def record_failure(app_url: str, target: str) -> None:
    """Record a selector failure to reduce its confidence."""
    cache = _load_cache()
    key = _cache_key(app_url, target)

    if key in cache:
        cache[key]["failures"] += 1
        cache[key]["confidence"] = max(
            0.0, cache[key]["confidence"] - 0.1
        )
        # Remove entries with very low confidence
        if cache[key]["confidence"] <= 0.1 and cache[key]["failures"] > 3:
            del cache[key]
        _save_cache()


def lookup_selector(app_url: str, target: str) -> dict | None:
    """Look up a cached selector for a target. Returns None if not found/low confidence."""
    cache = _load_cache()
    key = _cache_key(app_url, target)

    entry = cache.get(key)
    if entry and entry["confidence"] > 0.3:
        return entry
    return None


def get_cache_stats() -> dict:
    """Get statistics about the grounding cache."""
    cache = _load_cache()
    total = len(cache)
    if total == 0:
        return {"total_entries": 0, "avg_confidence": 0, "origins": []}

    origins = set()
    total_confidence = 0
    for key, entry in cache.items():
        total_confidence += entry["confidence"]
        origin = key.split("::")[0]
        origins.add(origin)

    return {
        "total_entries": total,
        "avg_confidence": round(total_confidence / total, 2),
        "origins": sorted(origins),
    }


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
    width = vp.get("width", 1920)
    height = vp.get("height", 1080)
    ctx = f"{context}\n\n" if context else ""

    prompt = _safe_format(VISION_LOCATE_PROMPT,
                          context=ctx, target=target, action_type=action_type,
                          intent=intent, width=width, height=height)

    try:
        raw = _call_chat(prompt, screenshot_b64=screenshot_b64)
        result = _extract_json(raw)
        result.setdefault("found", False)
        if result.get("found"):
            result.setdefault("confidence", 0.5)
            # Clamp coordinates to viewport bounds
            result["x"] = max(0, min(int(result.get("x", 0)), width))
            result["y"] = max(0, min(int(result.get("y", 0)), height))
        return result
    except Exception as e:
        logger.warning("vision_locate failed: %s", e)
        return {"found": False, "error": str(e)}


# --- Vision AI Fallback (Level 5) --- (legacy, to be removed in V5)


VISION_PROMPT = """You are TestRobin's element grounding assistant.

Given a screenshot of a web application, find the UI element described below.

Target element: {target}

Analyze the screenshot and return a JSON object:
{{
  "found": true/false,
  "description": "What the element looks like and where it is",
  "suggested_selector": "A CSS selector that might match this element",
  "element_type": "input|button|link|select|checkbox|radio|text|other",
  "context_text": "Visible text near the element that could help locate it"
}}

If the element is not visible in the screenshot, set found to false.
No markdown — JSON only.
"""


def vision_fallback(screenshot_b64: str, target: str) -> dict:
    """Use vision AI to describe an element when DOM strategies fail."""
    if not OPENAI_API_KEY:
        return {"found": False, "error": "No API key configured"}

    try:
        return _call_vision_api(screenshot_b64, target)
    except Exception as e:
        logger.warning("Vision fallback failed: %s", e)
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

Test step: {step_description}
Expected: {expected_result}

Look at the screenshot and answer ONE question:
Has the system delivered its FINAL, COMPLETE answer — or is it still working?

Think about it like a human would: if you were sitting in front of this screen, would you say
"the answer is here, I can read it" — or would you say "hold on, it's still thinking/loading/generating"?

Signs the system is STILL WORKING (not done yet):
- Progress indicators: "Responding...", "Models responding... (3/5)", spinning icons, progress bars
- Partial output: text that cuts off mid-sentence, responses still appearing one by one
- Loading states: spinners, skeleton screens, "Thinking...", "Generating..."
- The page is blank or shows only the user's input with no answer yet

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "description of what you see"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence describing what you see.

PASS = the final, complete answer is visible on screen. The system is done — nothing is still loading or generating.
FAIL = no answer yet, OR the system is still working on the answer (loading, generating, streaming, partially complete)."""

# Before/after comparison prompt (preferred — much more reliable)
COMPLETION_COMPARE_PROMPT = """{context}You are TestRobin, an automated test tool comparing two screenshots of the same web page.

The FIRST image is BEFORE — the page state right before an action was performed.
The SECOND image is AFTER — the page state now.

Test step: {step_description}
Expected: {expected_result}

Answer ONE question: Is the system's FINAL, COMPLETE answer now visible in the AFTER image?

Think about it like a human would: looking at the AFTER screenshot, would you say
"the answer is here, I can read it" — or "it's still working on it"?

PASS only when ALL of these are true:
- The system has delivered its final answer (not still generating/loading/streaming)
- The answer is relevant to what was expected
- There are no progress indicators, spinning icons, or "Responding..." states visible

FAIL when ANY of these are true:
- The AFTER image looks the same as BEFORE (nothing happened yet)
- The system is still working: progress bars, "Models responding... (3/5)", spinners, streaming text
- Only partial output appeared — more is clearly expected
- The page is loading or blank

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "what you see in the AFTER image"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence about whether the final answer is visible.

PASS = the final, complete answer is visible. The system is done.
FAIL = no answer yet, or the system is still working on it."""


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


def vision_validate_completion(screenshot_b64: str, step_description: str,
                               expected_result: str,
                               baseline_b64: str = None,
                               context: str = "") -> dict:
    """Use AI vision to validate that a page has finished loading/responding.

    When baseline_b64 is provided, uses before/after comparison (much more
    reliable). Falls back to single-screenshot assessment otherwise.

    Single-model approach: returns PASS/FAIL with confidence.
    Low confidence (<0.8) triggers HITL for human decision.
    """
    if not OPENAI_API_KEY:
        logger.info("No API key — skipping AI completion validation")
        return {"complete": True, "reason": "no API key, assuming complete"}

    ctx = (context + "\n") if context else ""

    try:
        if baseline_b64:
            # Before/after comparison mode — send both images
            prompt = COMPLETION_COMPARE_PROMPT.format(
                context=ctx,
                step_description=step_description,
                expected_result=expected_result or "N/A",
            )
            raw = _call_chat(prompt, images_b64=[baseline_b64, screenshot_b64],
                             model=None)
            logger.info("AI validation (compare mode) raw: %s", _trunc(raw, 300))
        else:
            # Single screenshot fallback
            prompt = COMPLETION_VALIDATE_PROMPT.format(
                context=ctx,
                step_description=step_description,
                expected_result=expected_result or "N/A",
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


def _call_vision_api(screenshot_b64: str, target: str) -> dict:
    """Call OpenAI vision API for element description."""
    prompt = VISION_PROMPT.format(target=target)
    content = _call_chat(prompt, screenshot_b64=screenshot_b64)
    result = _extract_json(content)
    result["source"] = "vision"
    return result


# --- Fuzzy Matching Utilities ---


def score_match(target: str, candidate: str) -> float:
    """Score how well a candidate text matches the target (0.0-1.0)."""
    if not target or not candidate:
        return 0.0

    target_words = set(target.lower().split())
    candidate_words = set(candidate.lower().split())

    if not target_words:
        return 0.0

    # Exact match
    if target.lower() == candidate.lower():
        return 1.0

    # Containment
    if target.lower() in candidate.lower():
        return 0.9

    if candidate.lower() in target.lower():
        return 0.8

    # Word overlap
    overlap = target_words & candidate_words
    if not overlap:
        return 0.0

    return len(overlap) / len(target_words)


def rank_candidates(target: str, candidates: list[dict],
                    text_key: str = "text") -> list[dict]:
    """Rank element candidates by match quality. Returns sorted by score."""
    scored = []
    for c in candidates:
        text = c.get(text_key, "") or ""
        # Also check label, ariaLabel, placeholder, name
        texts = [
            text,
            c.get("label", "") or "",
            c.get("ariaLabel", "") or "",
            c.get("placeholder", "") or "",
            c.get("name", "") or "",
        ]
        best_score = max(score_match(target, t) for t in texts)
        if best_score > 0:
            scored.append({**c, "match_score": round(best_score, 2)})

    scored.sort(key=lambda x: x["match_score"], reverse=True)
    return scored
