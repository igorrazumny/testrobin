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
    """
    if not COLDVAULT_API_KEY:
        raise RuntimeError("COLDVAULT_API_KEY not configured — compilation requires AI")
    return _compile_via_llm(parsed_steps)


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
