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

    return [_validate_compiled_step(i + 1, s) for i, s in enumerate(compiled)]


def _compile_via_rules(parsed_steps: list[dict]) -> list[dict]:
    """Lightweight rule-based fallback when LLM is unavailable."""
    # Ordered most-specific first to avoid shadowing
    ACTION_KEYWORDS = [
        ("select", ["select from", "dropdown", "pick from", "choose from"]),
        ("verify", ["verify", "confirm", "assert", "ensure", "validate", "expect", "should see", "should be", "check that", "check if", "check whether"]),
        ("navigate", ["navigate", "go to", "open", "visit", "browse", "url"]),
        ("type", ["type", "enter", "input", "fill", "write"]),
        ("scroll", ["scroll"]),
        ("wait", ["wait", "pause", "delay"]),
        ("clear", ["clear", "erase"]),
        ("click", ["click", "press", "tap", "check the checkbox", "check the box", "uncheck", "toggle"]),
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
