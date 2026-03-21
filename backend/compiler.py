"""TestRobin Step Compiler — converts parsed test steps into executable actions via LLM."""

import json
import logging
import os

import requests

logger = logging.getLogger("testrobin")

COLDVAULT_URL = os.getenv("COLDVAULT_URL", "https://coldvault.ai/api/v1")
COLDVAULT_API_KEY = os.getenv("COLDVAULT_API_KEY", "")

COMPILE_PROMPT = """You are TestRobin, an AI test execution assistant for pharma manufacturing systems.

Convert the following test case steps into executable action-intent objects.

Each step must become a JSON object with these fields:
- step_number: integer
- intent: what the step aims to achieve (human-readable)
- action_type: one of "click", "type", "scroll", "select", "clear", "navigate", "wait", "verify"
- target: description of the UI element to interact with (label, button text, field name)
- value: the value to type/select (null if not applicable)
- expected_result: what should happen after the action
- test_data: any test data referenced (null if none)

Return ONLY a JSON array of step objects. No explanation, no markdown.

Test case steps:
{steps}
"""


def compile_steps(parsed_steps: list[dict]) -> list[dict]:
    """Compile parsed test steps into executable action-intent objects.

    Uses ColdVault LLM API to interpret human-written steps and produce
    structured action objects that the orchestrator can execute.

    Falls back to rule-based compilation if LLM is unavailable.
    """
    if COLDVAULT_API_KEY:
        try:
            return _compile_via_llm(parsed_steps)
        except Exception as e:
            logger.warning("LLM compilation failed, falling back to rules: %s", e)

    return _compile_via_rules(parsed_steps)


def _compile_via_llm(parsed_steps: list[dict]) -> list[dict]:
    """Use ColdVault API to compile steps."""
    steps_text = "\n".join(
        f"{s['step_number']}. {s['description']}"
        + (f" (expected: {s['expected_result']})" if s.get("expected_result") else "")
        + (f" [data: {s['test_data']}]" if s.get("test_data") else "")
        for s in parsed_steps
    )

    prompt = COMPILE_PROMPT.format(steps=steps_text)

    resp = requests.post(
        f"{COLDVAULT_URL}/chat",
        headers={
            "Authorization": f"Bearer {COLDVAULT_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "messages": [{"role": "user", "content": prompt}],
            "model": "gemini-2.5-flash",
        },
        timeout=30,
    )
    resp.raise_for_status()

    data = resp.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")

    # Log consumption
    usage = data.get("usage", {})
    from backend.audit import log_consumption
    log_consumption("compile", data.get("model", "gemini-2.5-flash"),
                    usage.get("total_tokens", 0))

    # Extract JSON from response (strip markdown fences if present)
    content = content.strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1]
        content = content.rsplit("```", 1)[0]

    compiled = json.loads(content)

    # Validate structure
    if not isinstance(compiled, list):
        raise ValueError("LLM returned non-list response")

    return [_validate_compiled_step(i + 1, s) for i, s in enumerate(compiled)]


def _compile_via_rules(parsed_steps: list[dict]) -> list[dict]:
    """Rule-based fallback when LLM is unavailable.

    Uses first-match keyword position to infer action types from step descriptions.
    """
    compiled = []
    prev_target = None

    for step in parsed_steps:
        desc = step["description"]
        action_type = _infer_action_type(desc)
        target = _extract_target(desc, action_type)
        value = None

        if action_type == "type":
            value = (step.get("test_data")
                     or _extract_quoted_value(desc)
                     or _infer_type_value(desc))
            # If target is generic ("text input") and prev step clicked an input,
            # reuse the previous target so we find the same element
            if target == "text input" and prev_target:
                target = prev_target

        elif action_type in ("select",):
            value = step.get("test_data") or _extract_quoted_value(desc)

        compiled.append({
            "step_number": step["step_number"],
            "intent": desc,
            "action_type": action_type,
            "target": target,
            "value": value,
            "expected_result": step.get("expected_result", ""),
            "test_data": step.get("test_data"),
        })
        prev_target = target

    return compiled


# Keyword groups ordered by specificity (longer phrases first within each group)
_ACTION_KEYWORDS = {
    "navigate": ["navigate to", "go to", "browse to", "open", "visit"],
    "click": ["click on", "click", "press", "tap", "hit"],
    "type": ["type in", "type into", "type", "enter text", "enter a",
             "enter the", "enter", "fill in", "fill"],
    "select": ["select", "choose", "pick"],
    "scroll": ["scroll to", "scroll down to", "scroll"],
    "verify": ["verify that", "verify", "check that", "check",
               "confirm", "assert", "ensure", "should"],
    "wait": ["wait for", "wait", "pause"],
    "clear": ["clear", "erase"],
}


def _infer_action_type(description: str) -> str:
    """Infer action type by finding which keyword appears FIRST in the description."""
    desc_lower = description.lower()
    best_action = "click"
    best_pos = len(desc_lower) + 1

    for action, keywords in _ACTION_KEYWORDS.items():
        for kw in keywords:
            pos = desc_lower.find(kw)
            if pos != -1 and pos < best_pos:
                best_pos = pos
                best_action = action
                break  # first (longest) keyword match per action wins

    return best_action


def _extract_quoted_value(text: str) -> str | None:
    """Extract a quoted value from text, e.g., 'Enter "MAT-12345"' -> 'MAT-12345'."""
    import re
    match = re.search(r'"([^"]+)"', text)
    if match:
        return match.group(1)
    match = re.search(r"'([^']+)'", text)
    if match:
        return match.group(1)
    return None


def _infer_type_value(description: str) -> str | None:
    """Generate a sensible default value when the step says to type something
    but doesn't specify an exact value (e.g., 'type a simple question')."""
    desc_lower = description.lower()

    if any(w in desc_lower for w in ["question", "query", "ask", "message"]):
        return "What can you help me with?"

    if any(w in desc_lower for w in ["search", "find", "look"]):
        return "test search query"

    if any(w in desc_lower for w in ["name", "username"]):
        return "TestRobin User"

    if any(w in desc_lower for w in ["email"]):
        return "test@testrobin.ai"

    if any(w in desc_lower for w in ["password"]):
        return "TestPassword123!"

    return None


def _extract_target(description: str, action_type: str) -> str:
    """Extract the target element from a step description.

    Strategy:
    1. If description mentions a placeholder, use the placeholder text
    2. If description mentions button/link text, extract the text alternatives
    3. Otherwise strip action keywords and prepositions
    """
    import re

    # Strategy 1: Extract placeholder text — best target for findElement
    placeholder_match = re.search(
        r'placeholder\s+["\']([^"\']+)["\']', description, re.IGNORECASE)
    if not placeholder_match:
        placeholder_match = re.search(
            r'placeholder\s+"([^"]+)"', description, re.IGNORECASE)
    if placeholder_match:
        return placeholder_match.group(1)

    # Strategy 2: Extract button/link text alternatives
    # "button containing text "Send" or "Ask" or "Debate"" → "Send||Ask||Debate"
    if action_type == "click":
        text_alts = re.findall(r'"([^"]+)"', description)
        if text_alts:
            return "||".join(text_alts)  # Pipe-delimited alternatives

    # Strategy 3: Extract URL for navigate
    if action_type == "navigate":
        url_match = re.search(r'https?://[^\s"\']+', description)
        if url_match:
            return url_match.group(0)

    # Strategy 4: For type actions, target should describe the element, not what to type.
    # If the description is about "type a question/message", target the input field generically.
    if action_type == "type":
        desc_lower = description.lower()
        if any(w in desc_lower for w in ["question", "query", "message", "text",
                                          "comment", "response", "answer"]):
            return "text input"

    # Strategy 5: Strip action keywords and prepositions
    return _strip_action_words(description, action_type)


def _strip_action_words(description: str, action_type: str) -> str:
    """Remove action keywords and prepositions to isolate the target."""
    text = description

    keywords = _ACTION_KEYWORDS.get(action_type, [])
    for word in keywords:
        lower = text.lower()
        idx = lower.find(word)
        if idx != -1:
            text = text[idx + len(word):].strip()
            break

    # Remove common prepositions at the start
    for prep in ["the ", "on ", "in ", "into ", "to ", "a ", "an "]:
        if text.lower().startswith(prep):
            text = text[len(prep):]

    return text.strip() or description


def _validate_compiled_step(step_number: int, step: dict) -> dict:
    """Validate and normalize a compiled step from LLM output."""
    valid_actions = {"click", "type", "scroll", "select", "clear", "navigate", "wait", "verify"}

    action_type = step.get("action_type", "click")
    if action_type not in valid_actions:
        action_type = "click"

    return {
        "step_number": step.get("step_number", step_number),
        "intent": step.get("intent", ""),
        "action_type": action_type,
        "target": step.get("target", ""),
        "value": step.get("value"),
        "expected_result": step.get("expected_result", ""),
        "test_data": step.get("test_data"),
    }
