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
OPENAI_MODEL = os.getenv("TESTROBIN_OPENAI_MODEL", "gpt-5.2")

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


# --- Vision AI Fallback (Level 5) ---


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
COMPLETION_VALIDATE_PROMPT = """You are TestRobin, an automated test execution tool analyzing a screenshot.

IMPORTANT: Ignore any overlay panels, browser extensions, or side panels visible in the screenshot.
Focus ONLY on the main web application content area.

Test step: {step_description}
Expected: {expected_result}

Look at the MAIN content area of the screenshot and answer:
1. Is there substantive text content visible that matches the expected result?
   (A paragraph or more of meaningful text counts as substantive.)
2. Are there ONLY loading indicators with no actual content? (spinners, "Loading...", skeleton screens)
3. Is the response STILL BEING GENERATED? Look for these streaming indicators:
   - Text that ends mid-sentence or mid-word (incomplete thought)
   - A blinking cursor or typing indicator at the end of text
   - Text that appears to be growing/streaming (partial paragraphs, no conclusion)
   - "Generating...", "Thinking...", "Writing...", progress dots, or similar
   - Response that has content but clearly hasn't finished (no closing statement, abrupt cutoff)
   - A visible streaming animation or token-by-token text appearance

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "description of what you see"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence describing what you see.

PASS = a COMPLETE, FINISHED response matching the expected result is visible. The response has ended — no streaming in progress.
FAIL = page is blank, only loading indicators, no matching content, OR the response is STILL BEING GENERATED (streaming/incomplete). A partial response that is still appearing is a FAIL."""

# Before/after comparison prompt (preferred — much more reliable)
COMPLETION_COMPARE_PROMPT = """You are TestRobin, an automated test tool comparing two screenshots of the same web page.

The FIRST image is BEFORE — the page state right before an action was performed.
The SECOND image is AFTER — the page state now.

Test step: {step_description}
Expected: {expected_result}

Compare the two images and determine:
Has NEW meaningful content appeared in the AFTER image that was NOT present in the BEFORE image?
AND — critically — is that new content COMPLETE (fully generated, not still streaming)?

Examples of meaningful COMPLETE new content: a finished chat response, form results, data tables, confirmation messages, loaded page sections.

NOT a pass — these are all FAIL:
- Only a loading spinner appeared, cursor changed, minor layout shift, same content
- New text appeared but is STILL BEING GENERATED (streaming). Signs of streaming:
  * Text ends mid-sentence or mid-word
  * A blinking cursor or typing indicator at the end of the new text
  * Text appears partial — no conclusion, no complete thought
  * "Generating...", "Thinking...", progress dots visible
  * The response is clearly growing/in-progress (compare text length — if it looks like only a fraction of a full response, it's probably still streaming)

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "what changed between before and after"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence describing the change (or lack thereof).

PASS = new substantive content appeared in AFTER that was not in BEFORE, AND that content is COMPLETE (fully rendered, not still streaming).
FAIL = no meaningful new content, only loading indicators, OR new content is still being generated/streamed (incomplete response)."""


# Response quality prompt (for verify steps — we already know content appeared)
RESPONSE_QUALITY_PROMPT = """You are TestRobin, an automated test tool evaluating an AI response.

The user submitted this question/prompt to the application:
"{user_prompt}"

Test step: {step_description}
Expected: {expected_result}

Look at the screenshot and find the most recent AI/system response.

Evaluate:
1. Is there a visible response to the user's question?
2. Is the response meaningful, coherent, and relevant to what was asked?
   (It does NOT need to be perfect — just substantive and on-topic.)
3. Is the response COMPLETE? A response that is still being generated/streamed is NOT complete.
   Signs of an incomplete/streaming response:
   - Text ends mid-sentence or mid-word
   - Blinking cursor or typing indicator at the end
   - "Generating...", "Thinking...", progress indicators
   - The response looks truncated — starts an idea but doesn't finish it

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "description of the response quality"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence about the response quality.

PASS = a meaningful, relevant, COMPLETE response to the user's question is visible. The response has finished generating.
FAIL = no response visible, response is irrelevant/empty/error, OR the response is still being generated (streaming in progress, incomplete text)."""


def vision_validate_response_quality(screenshot_b64: str, user_prompt: str,
                                      step_description: str,
                                      expected_result: str) -> dict:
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
        prompt = RESPONSE_QUALITY_PROMPT.format(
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
                               baseline_b64: str = None) -> dict:
    """Use AI vision to validate that a page has finished loading/responding.

    When baseline_b64 is provided, uses before/after comparison (much more
    reliable). Falls back to single-screenshot assessment otherwise.

    Single-model approach: returns PASS/FAIL with confidence.
    Low confidence (<0.8) triggers HITL for human decision.
    """
    if not OPENAI_API_KEY:
        logger.info("No API key — skipping AI completion validation")
        return {"complete": True, "reason": "no API key, assuming complete"}

    try:
        if baseline_b64:
            # Before/after comparison mode — send both images
            prompt = COMPLETION_COMPARE_PROMPT.format(
                step_description=step_description,
                expected_result=expected_result or "N/A",
            )
            raw = _call_chat(prompt, images_b64=[baseline_b64, screenshot_b64],
                             model=None)
            logger.info("AI validation (compare mode) raw: %s", _trunc(raw, 300))
        else:
            # Single screenshot fallback
            prompt = COMPLETION_VALIDATE_PROMPT.format(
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
