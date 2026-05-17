"""TestRobin Step Compiler — converts parsed test steps into executable actions via the ColdVault Platform."""

import json
import logging
import os
import re

import requests

from backend.step_patterns import merge_parsed_pairs as _merge_parsed_pairs

logger = logging.getLogger("testrobin")

# REQ-041: route through ColdVault Platform instead of api.openai.com directly.
# COMPILE_MODEL accepts Platform canonical names (openai-gpt, anthropic-opus,
# google-gemini, etc.) — Platform handles version resolution.
COLDVAULT_API_URL = os.getenv("COLDVAULT_API_URL", "https://api.coldvault.ai")
COLDVAULT_API_KEY = os.getenv("COLDVAULT_API_KEY", "")
COMPILE_MODEL = os.getenv("COMPILE_MODEL", "openai-gpt")

COMPILE_PROMPT = """You are TestRobin, an AI test execution assistant for pharma manufacturing systems.

Convert the following test case steps into executable action-intent objects.

Each step must become a JSON object with these fields:
- step_number: integer
- intent: the FULL step description preserving ALL details — exact text to type, exact URLs, exact keywords to verify. Example: "Type 'What is the largest planet in our solar system?' into the chat input field" NOT "Enter the question into the chat input"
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
    if not COLDVAULT_API_KEY:
        raise RuntimeError(
            "COLDVAULT_API_KEY not set — cannot compile steps "
            "(REQ-041: compiler now routes through ColdVault Platform)"
        )

    # REQ-034: merge adjacent click-on-input + type step descriptions BEFORE
    # the LLM compilation pass, so the dashboard's compiled-step display
    # matches what the agent will actually execute (single atomic type_text).
    # _merge_parsed_pairs (from step_patterns) returns a new list with
    # shallow-copied dicts — does NOT mutate caller data.
    merged = _merge_parsed_pairs(parsed_steps)
    if len(merged) != len(parsed_steps):
        logger.info(
            "compile_steps: merged %d click+type pair(s); %d -> %d parsed steps",
            len(parsed_steps) - len(merged), len(parsed_steps), len(merged),
        )
    parsed_steps = merged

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

    # System/user message separation prevents prompt injection.
    # REQ-041: Platform /api/v1/inference is OpenAI-compatible for the
    # text-only single-turn shape this compiler uses.
    system_prompt = COMPILE_PROMPT.replace("\n\nTest case steps:\n{steps}\n", "")
    resp = requests.post(
        f"{COLDVAULT_API_URL}/api/v1/inference",
        headers={
            "Authorization": f"Bearer {COLDVAULT_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Test case steps:\n{steps_text}"},
            ],
            "model": COMPILE_MODEL,
        },
        timeout=30,
    )
    resp.raise_for_status()

    data = resp.json()
    # REQ-041: Platform /api/v1/inference returns {response: "..."} — NOT
    # OpenAI's {choices: [{message: {content: ...}}]} shape. Confirmed in
    # benchmark/src/pipeline/run_benchmark.py:218 (`data.get('response', '')`).
    content = data.get("response", "") or ""

    # Log consumption. Resolved model id comes from the X-Resolved-Model-Id
    # response header (REQ-067) when Platform serves a single-mode call;
    # token usage isn't currently exposed on Platform responses, so log 0.
    resolved_model = (
        resp.headers.get("X-Resolved-Model-Id")
        or resp.headers.get("x-resolved-model-id")
        or COMPILE_MODEL
    )
    from backend.audit import log_consumption
    log_consumption("compile", resolved_model, 0)

    # Extract JSON from response (strip markdown fences if present)
    content = (content or "").strip()
    content = re.sub(r'^```\w*\n?', '', content)
    content = re.sub(r'\n?```\s*$', '', content)
    content = content.strip()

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

    action_type = step.get("action_type")
    if not action_type or action_type not in valid_actions:
        raise RuntimeError(f"Step {step_number}: LLM returned invalid action_type '{action_type}'")

    target = step.get("target") or ""
    intent = step.get("intent") or ""
    confidence = step.get("confidence")
    if confidence not in ("high", "low"):
        confidence = "low"
        step.setdefault("ambiguity", "LLM did not return a confidence classification")

    # For navigate steps, ensure target is a URL
    if action_type == "navigate":
        url_match = re.search(r'https?://[^\s"\']+', target)
        if not url_match:
            url_match = re.search(r'https?://[^\s"\']+', intent)
        if url_match:
            target = url_match.group(0)
        else:
            confidence = "low"
            step.setdefault("ambiguity", "Navigate action but no URL found in the step")
            step.setdefault("suggestion", "Include the full URL, e.g.: Navigate to https://example.com")

    # Enforce: low confidence must have suggestion + ambiguity
    if confidence == "low":
        if not step.get("suggestion"):
            step["suggestion"] = f"Rephrase step {step_number} to be more specific about the intended action"
        if not step.get("ambiguity"):
            step["ambiguity"] = "LLM was not confident about how to interpret this step"

    return {
        "step_number": step.get("step_number", step_number),
        "intent": intent,
        "action_type": action_type,
        "confidence": confidence,
        "suggestion": step.get("suggestion"),
        "ambiguity": step.get("ambiguity"),
        "target": target,
        "value": step.get("value"),
        "expected_result": step.get("expected_result", ""),
        "test_data": step.get("test_data"),
    }
