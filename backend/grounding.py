"""TestRobin Element Grounding Engine — learned selectors + vision fallback (TR-203)."""

import json
import logging
import os
import re
import time
from pathlib import Path

import requests

logger = logging.getLogger("testrobin")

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
    if not COLDVAULT_API_KEY:
        return {"found": False, "error": "No API key configured"}

    try:
        return _call_vision_api(screenshot_b64, target)
    except Exception as e:
        logger.warning("Vision fallback failed: %s", e)
        return {"found": False, "error": str(e)}


def _call_chat(prompt: str, screenshot_b64: str = None,
               model: str = "gpt-5.4", provider: str = "coldvault") -> str:
    """Call an AI model. Routes to ColdVault or xAI based on provider.

    provider="coldvault" → ColdVault /api/chat (custom format: message + models + images)
    provider="xai" → xAI direct API (OpenAI-compatible /chat/completions)
    """
    if provider == "xai":
        # xAI: OpenAI-compatible format
        content = [{"type": "text", "text": prompt}]
        if screenshot_b64:
            content.append({"type": "image_url", "image_url": {
                "url": f"data:image/png;base64,{screenshot_b64}"
            }})
        resp = requests.post(
            f"{XAI_API_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {XAI_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "messages": [{"role": "user", "content": content}],
                "model": model,
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("choices", [{}])[0].get("message", {}).get("content", "")
    else:
        # ColdVault: custom API format
        payload = {
            "message": prompt,
            "mode": "standard",
            "models": [model],
            "vault_mode": False,  # Partner mode for frontier models
        }
        if screenshot_b64:
            payload["images"] = [f"data:image/png;base64,{screenshot_b64}"]
        resp = requests.post(
            f"{COLDVAULT_URL}/api/chat",
            headers={
                "Authorization": f"Bearer {COLDVAULT_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("response", "")


def _trunc(text: str, max_len: int = 100) -> str:
    """Truncate for logging."""
    return text[:max_len] + "..." if len(text) > max_len else text


# --- AI Completion Validation ---

COMPLETION_ASSESS_PROMPT = """You are TestRobin, an automated test execution tool.

Look at this screenshot of a web application. The test step was:
Step description: {step_description}
Expected result: {expected_result}

Analyze the screenshot and describe what you see:
- Is the page still loading, streaming, or processing something?
- Is there a complete, final response visible?
- Does the visible content match what the test step expected?

Describe what you observe. Be specific about whether content appears
complete or if there are loading indicators, spinners, or partial content."""

COMPLETION_JUDGE_PROMPT = """A test automation tool asked an AI to evaluate a screenshot.
The test step was: {step_description}
Expected: {expected_result}

The AI's assessment was:
{assessment}

Based on this assessment, is the test step result PASS or FAIL?
- PASS means: the expected outcome is visible and the page is done loading
- FAIL means: the page is still loading, content is incomplete, or the
  expected outcome is not visible

Answer with just one word: PASS or FAIL"""


def vision_validate_completion(screenshot_b64: str, step_description: str,
                               expected_result: str) -> dict:
    """Use AI vision to validate that a page has finished loading/responding.

    Three-stage approach:
    1. Strong model assesses the screenshot (free-form)
    2. Two light models classify the assessment as PASS/FAIL
    3. Majority vote determines result
    """
    if not COLDVAULT_API_KEY:
        logger.info("No API key — skipping AI completion validation")
        return {"complete": True, "reason": "no API key, assuming complete"}

    try:
        # Stage 1: Strong model assesses the screenshot
        assess_prompt = COMPLETION_ASSESS_PROMPT.format(
            step_description=step_description,
            expected_result=expected_result or "N/A",
        )
        assessment = _call_chat(assess_prompt, screenshot_b64=screenshot_b64,
                                model="gpt-5.4")
        logger.info("AI assessment: %s", _trunc(assessment, 200))

        # Stage 2: Two light models judge PASS/FAIL (majority vote)
        # Judge 1: Grok light via xAI direct API
        # Judge 2: GPT light via ColdVault API
        judge_prompt = COMPLETION_JUDGE_PROMPT.format(
            step_description=step_description,
            expected_result=expected_result or "N/A",
            assessment=assessment,
        )
        judges = [
            ("grok-4.20-experimental-beta-0304-non-reasoning", "xai"),
            ("gpt-5-mini", "coldvault"),
        ]
        votes = []
        for model, provider in judges:
            if provider == "xai" and not XAI_API_KEY:
                continue
            if provider == "coldvault" and not COLDVAULT_API_KEY:
                continue
            try:
                verdict = _call_chat(judge_prompt, model=model,
                                     provider=provider)
                vote = "PASS" if "PASS" in verdict.upper() else "FAIL"
                votes.append(vote)
                logger.info("Judge %s voted: %s", model, vote)
            except Exception as e:
                logger.warning("Judge %s failed: %s", model, e)

        if not votes:
            return {"complete": True, "reason": "no judges available",
                    "assessment": assessment}

        # Judges must AGREE. Disagreement = "undecided" for caller to handle
        if len(votes) == 2 and votes[0] != votes[1]:
            return {
                "complete": None,  # undecided — caller should ask user
                "reason": "judges disagree",
                "assessment": assessment,
                "votes": votes,
            }

        is_pass = votes[0] == "PASS"
        return {
            "complete": is_pass,
            "reason": f"judges agree: {votes[0]}",
            "assessment": assessment,
            "votes": votes,
        }

    except Exception as e:
        logger.error("AI completion validation failed: %s", e)
        return {"complete": False, "reason": f"validation error: {e}"}


def _call_vision_api(screenshot_b64: str, target: str) -> dict:
    """Call ColdVault vision API for element description."""
    prompt = VISION_PROMPT.format(target=target)

    resp = requests.post(
        f"{COLDVAULT_URL}/api/chat",
        headers={
            "Authorization": f"Bearer {COLDVAULT_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "message": prompt,
            "mode": "standard",
            "models": ["gpt-5.4"],
            "images": [f"data:image/png;base64,{screenshot_b64}"],
            "vault_mode": False,
        },
        timeout=30,
    )
    resp.raise_for_status()

    data = resp.json()
    content = data.get("response", "")

    content = content.strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1]
        content = content.rsplit("```", 1)[0]

    result = json.loads(content)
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
