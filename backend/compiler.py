"""TestRobin Step Compiler — converts parsed test steps into executable actions via LLM."""

import json
import logging
import os
import re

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
- confidence: "high" or "low" — how confident you are in the action_type classification
- suggestion: null if confidence is "high". If confidence is "low", provide a suggested rephrasing that would make the step unambiguous. Example: "Try: Type \\"hello\\" into the search field"
- ambiguity: null if confidence is "high". If confidence is "low", briefly explain what is unclear. Example: "Could mean click the input field or type text into it"
- target: for "navigate" steps this MUST be the full URL (e.g. "https://coldvault.ai"). For other action types, this is the UI element description (label, button text, field name, placeholder text).
- value: the value to type/select (null if not applicable)
- expected_result: what should happen after the action
- test_data: any test data referenced (null if none)

IMPORTANT RULES:
1. For "navigate" action_type, always extract the exact URL from the step text. Never use "URL bar" or "address bar" as target — use the actual URL.
2. Each step should be ONE action. If a step describes multiple actions, mark confidence as "low" and suggest splitting.
3. If the step is vague about WHAT action to perform (e.g. "interact with the form"), mark confidence as "low".
4. If the step clearly describes one action (e.g. "click Submit", "type hello in the search box", "go to https://example.com"), mark confidence as "high".

Return ONLY a JSON array of step objects. No explanation, no markdown.

Test case steps:
{steps}
"""


def compile_steps(parsed_steps: list[dict]) -> list[dict]:
    """Compile parsed test steps into executable action-intent objects.

    Uses OpenAI API to interpret human-written steps and produce
    structured action objects that the orchestrator can execute.
    Raises RuntimeError if LLM is unavailable — entire pipeline requires LLM.

    Returns list of compiled steps. Steps with confidence="low" have
    suggestion and ambiguity fields for the user to resolve before execution.
    """
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY not set — cannot compile steps (LLM required)")
    try:
        return _compile_via_llm(parsed_steps)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"LLM compilation failed: {exc}") from exc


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
        raise RuntimeError(f"LLM returned invalid JSON: {exc}") from exc

    if not isinstance(compiled, list):
        raise RuntimeError("LLM returned non-list response")

    return [_validate_compiled_step(i + 1, s) for i, s in enumerate(compiled)]


def _validate_compiled_step(step_number: int, step: dict) -> dict:
    """Validate and normalize a compiled step from LLM output.

    Only structural checks — no keyword overrides. LLM decides action_type.
    """
    valid_actions = {"click", "type", "scroll", "select", "clear", "navigate", "wait", "verify"}

    action_type = step.get("action_type", "click")
    if action_type not in valid_actions:
        logger.warning("Step %d: invalid action_type '%s', defaulting to click", step_number, action_type)
        action_type = "click"

    target = step.get("target", "")
    confidence = step.get("confidence", "high")

    # For navigate steps, ensure target is a URL
    if action_type == "navigate":
        url_match = re.search(r'https?://[^\s"\']+', target)
        if not url_match:
            url_match = re.search(r'https?://[^\s"\']+', step.get("intent", ""))
        if url_match:
            target = url_match.group(0)
        else:
            logger.warning("Step %d: navigate without URL, marking as ambiguous", step_number)
            confidence = "low"
            step["ambiguity"] = step.get("ambiguity") or "Navigate action but no URL found in the step"
            step["suggestion"] = step.get("suggestion") or "Include the full URL, e.g.: Navigate to https://example.com"

    return {
        "step_number": step.get("step_number", step_number),
        "intent": step.get("intent", ""),
        "action_type": action_type,
        "confidence": confidence,
        "suggestion": step.get("suggestion"),
        "ambiguity": step.get("ambiguity"),
        "target": target,
        "value": step.get("value"),
        "expected_result": step.get("expected_result", ""),
        "test_data": step.get("test_data"),
    }
