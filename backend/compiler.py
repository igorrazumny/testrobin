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

    Uses keyword matching to infer action types from step descriptions.
    """
    compiled = []

    for step in parsed_steps:
        desc = step["description"].lower()
        action_type = "click"
        target = step["description"]
        value = None

        if any(kw in desc for kw in ["type", "enter", "input", "fill"]):
            action_type = "type"
            value = step.get("test_data") or _extract_quoted_value(step["description"])
            target = _extract_target_from_desc(step["description"], action_type)

        elif any(kw in desc for kw in ["click", "press", "tap", "hit"]):
            action_type = "click"
            target = _extract_target_from_desc(step["description"], action_type)

        elif any(kw in desc for kw in ["select", "choose", "pick"]):
            action_type = "select"
            value = step.get("test_data") or _extract_quoted_value(step["description"])
            target = _extract_target_from_desc(step["description"], action_type)

        elif any(kw in desc for kw in ["scroll"]):
            action_type = "scroll"
            target = _extract_target_from_desc(step["description"], action_type)

        elif any(kw in desc for kw in ["navigate", "go to", "open"]):
            action_type = "navigate"
            target = _extract_target_from_desc(step["description"], action_type)

        elif any(kw in desc for kw in ["verify", "check", "confirm", "assert", "should"]):
            action_type = "verify"
            target = step["description"]

        elif any(kw in desc for kw in ["wait", "pause"]):
            action_type = "wait"

        elif any(kw in desc for kw in ["clear", "delete", "remove", "erase"]):
            action_type = "clear"
            target = _extract_target_from_desc(step["description"], action_type)

        compiled.append({
            "step_number": step["step_number"],
            "intent": step["description"],
            "action_type": action_type,
            "target": target,
            "value": value,
            "expected_result": step.get("expected_result", ""),
            "test_data": step.get("test_data"),
        })

    return compiled


def _extract_quoted_value(text: str) -> str | None:
    """Extract a quoted value from text, e.g., 'Enter "MAT-12345"' -> 'MAT-12345'."""
    for quote in ['"', "'"]:
        if quote in text:
            parts = text.split(quote)
            if len(parts) >= 3:
                return parts[1]
    return None


def _extract_target_from_desc(description: str, action_type: str) -> str:
    """Extract the target element from a step description.

    Removes action keywords and common prepositions to isolate the target.
    """
    text = description

    # Remove action keywords
    action_words = {
        "click": ["click", "click on", "press", "tap", "hit"],
        "type": ["type", "enter", "input", "fill in", "fill"],
        "select": ["select", "choose", "pick"],
        "scroll": ["scroll to", "scroll down to", "scroll"],
        "navigate": ["navigate to", "go to", "open"],
        "clear": ["clear", "delete", "remove", "erase"],
    }

    for word in action_words.get(action_type, []):
        lower = text.lower()
        idx = lower.find(word)
        if idx != -1:
            text = text[idx + len(word):].strip()
            break

    # Remove common prepositions at the start
    for prep in ["the ", "on ", "in ", "into ", "to ", "a ", "an "]:
        if text.lower().startswith(prep):
            text = text[len(prep):]

    # Remove quoted values (they're the value, not the target)
    for quote in ['"', "'"]:
        if quote in text:
            parts = text.split(quote)
            text = parts[0].strip()
            if text.endswith(" as") or text.endswith(" with") or text.endswith(" to"):
                text = text.rsplit(" ", 1)[0]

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
