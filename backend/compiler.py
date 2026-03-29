"""TestRobin Step Compiler — converts parsed test steps into executable actions via LLM."""

import json
import logging
import os

import requests

logger = logging.getLogger("testrobin")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
COMPILE_MODEL = os.getenv("COMPILE_MODEL", "gpt-4.1-mini")

COMPILE_PROMPT = """You are TestRobin, an AI test execution assistant for pharma manufacturing systems.

Convert the following test case steps into executable action-intent objects.

Each step must become a JSON object with these fields:
- step_number: integer
- intent: what the step aims to achieve (human-readable)
- action_type: one of "click", "type", "scroll", "select", "clear", "navigate", "wait", "verify"
- target: for "navigate" steps this MUST be the full URL (e.g. "https://coldvault.ai"). For other action types, this is the UI element description (label, button text, field name, placeholder text).
- value: the value to type/select (null if not applicable)
- expected_result: what should happen after the action
- test_data: any test data referenced (null if none)

IMPORTANT: For "navigate" action_type, always extract the exact URL from the step text. Never use "URL bar" or "address bar" as target — use the actual URL.

Return ONLY a JSON array of step objects. No explanation, no markdown.

Test case steps:
{steps}
"""


def compile_steps(parsed_steps: list[dict]) -> list[dict]:
    """Compile parsed test steps into executable action-intent objects.

    Uses OpenAI API to interpret human-written steps and produce
    structured action objects that the orchestrator can execute.
    Falls back to rule-based compilation if API is unavailable.
    """
    if not OPENAI_API_KEY:
        logger.warning("OPENAI_API_KEY not set — using rule-based fallback")
        return _compile_via_rules(parsed_steps)
    try:
        return _compile_via_llm(parsed_steps)
    except Exception as exc:
        logger.error("LLM compilation failed (%s) — falling back to rules", exc)
        return _compile_via_rules(parsed_steps)


def _compile_via_llm(parsed_steps: list[dict]) -> list[dict]:
    """Use OpenAI API to compile steps."""
    steps_text = "\n".join(
        f"{s['step_number']}. {s['description']}"
        + (f" (expected: {s['expected_result']})" if s.get("expected_result") else "")
        + (f" [data: {s['test_data']}]" if s.get("test_data") else "")
        for s in parsed_steps
    )

    prompt = COMPILE_PROMPT.format(steps=steps_text)

    resp = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "messages": [{"role": "user", "content": prompt}],
            "model": COMPILE_MODEL,
        },
        timeout=30,
    )
    resp.raise_for_status()

    data = resp.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")

    # Log consumption
    usage = data.get("usage", {})
    from backend.audit import log_consumption
    log_consumption("compile", data.get("model", COMPILE_MODEL),
                    usage.get("total_tokens", 0))

    # Extract JSON from response (strip markdown fences if present)
    content = (content or "").strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1]
        content = content.rsplit("```", 1)[0]

    try:
        compiled = json.loads(content)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.error("LLM returned invalid JSON (%s) — falling back to rules", exc)
        return _compile_via_rules(parsed_steps)

    # Validate structure
    if not isinstance(compiled, list):
        logger.error("LLM returned non-list response — falling back to rules")
        return _compile_via_rules(parsed_steps)

    return [_validate_compiled_step(i + 1, s, parsed_steps[i] if i < len(parsed_steps) else None)
            for i, s in enumerate(compiled)]


def _compile_via_rules(parsed_steps: list[dict]) -> list[dict]:
    """Lightweight rule-based fallback when LLM is unavailable."""
    # Ordered most-specific first to avoid shadowing
    # Priority: verify > wait > navigate > click > type > scroll > select > clear
    # Click before type prevents "input field" matching "input" → type
    ACTION_KEYWORDS = [
        ("verify", ["verify", "confirm", "assert", "ensure", "validate", "expect", "should see", "should be", "check that", "check if", "check whether"]),
        ("wait", ["wait", "pause", "delay"]),
        ("navigate", ["navigate", "go to", "open", "visit", "browse", "url"]),
        ("click", ["click", "press", "tap", "check the checkbox", "check the box", "uncheck", "toggle"]),
        ("type", ["type", "enter", "input", "fill", "write"]),
        ("scroll", ["scroll"]),
        ("select", ["select from", "dropdown", "pick from", "choose from"]),
        ("clear", ["clear", "erase"]),
    ]
    compiled = []
    for step in parsed_steps:
        desc = step.get("description", "").lower()
        action_type = "click"  # default
        for action, keywords in ACTION_KEYWORDS:
            if any(kw in desc for kw in keywords):
                action_type = action
                break
        compiled.append({
            "step_number": step.get("step_number", len(compiled) + 1),
            "intent": step.get("description", ""),
            "action_type": action_type,
            "target": step.get("description", ""),
            "value": step.get("test_data"),
            "expected_result": step.get("expected_result", ""),
            "test_data": step.get("test_data"),
        })
    return compiled


def _validate_compiled_step(step_number: int, step: dict, original_step: dict | None = None) -> dict:
    """Validate and normalize a compiled step from LLM output."""
    import re
    valid_actions = {"click", "type", "scroll", "select", "clear", "navigate", "wait", "verify"}

    action_type = step.get("action_type", "click")
    if action_type not in valid_actions:
        action_type = "click"

    target = step.get("target", "")

    # Override action_type based on keywords from LLM's intent (primary)
    # original_step is NOT reliable — index mismatch when LLM reorders steps
    # causes parsed_steps[i] to point to wrong step, making overrides destructive
    desc_lower = step.get("intent", "").lower()
    if not desc_lower and original_step:
        desc_lower = original_step.get("description", "").lower()

    if desc_lower:
        if any(kw in desc_lower for kw in ("verify", "confirm that", "check that", "ensure that", "assert")):
            action_type = "verify"
        elif any(kw in desc_lower for kw in ("wait for", "wait until", "wait for the")):
            action_type = "wait"
        elif any(kw in desc_lower for kw in ("navigate to", "go to http", "open http")) and re.search(r'https?://', desc_lower):
            action_type = "navigate"
        elif any(kw in desc_lower for kw in ("click ", "press ", "tap ", "submit ", "send ")):
            action_type = "click"
        elif any(kw in desc_lower for kw in ("type ", "enter ", "input ", "write ", "fill in")):
            action_type = "type"
        elif any(kw in desc_lower for kw in ("scroll ",)):
            action_type = "scroll"
        elif any(kw in desc_lower for kw in ("select ", "choose ", "pick ")):
            action_type = "select"
        elif any(kw in desc_lower for kw in ("clear ", "erase ", "delete ")):
            action_type = "clear"

    # For navigate steps, ensure target is a URL — search everywhere for it
    if action_type == "navigate":
        url_match = re.search(r'https?://[^\s"\']+', target)
        if not url_match:
            url_match = re.search(r'https?://[^\s"\']+', step.get("intent", ""))
        if not url_match and original_step:
            url_match = re.search(r'https?://[^\s"\']+', original_step.get("description", ""))
        if url_match:
            target = url_match.group(0)
        else:
            # No URL found — LLM wrongly classified as navigate. Fall back to click.
            logger.warning("Step %d: action_type=navigate but no URL found, falling back to click", step_number)
            action_type = "click"

    llm_action = step.get("action_type", "?")
    if action_type != llm_action:
        logger.info("Step %d: action_type override %s → %s (from: %s)",
                    step_number, llm_action, action_type, desc_lower[:60])

    return {
        "step_number": step.get("step_number", step_number),
        "intent": step.get("intent", ""),
        "action_type": action_type,
        "target": target,
        "value": step.get("value"),
        "expected_result": step.get("expected_result", ""),
        "test_data": step.get("test_data"),
    }
