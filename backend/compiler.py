"""TestRobin Step Compiler — converts parsed test steps into executable actions via LLM."""

import json
import logging
import os
import re

import requests

from backend.step_patterns import merge_parsed_pairs as _merge_parsed_pairs
# REQ-434: provider dispatch. Compiler uses role="compile" so it can be
# swapped independently from the agent vision path (different cost/quality
# tradeoffs — compiler is text-only, vision is the hard one).
from backend.inference_provider import call_chat as _provider_call_chat

logger = logging.getLogger("testrobin")

# REQ-434: OPENAI_API_KEY kept for the explicit no-key error message
# below; COMPILE_MODEL removed because inference_provider._resolve reads
# COMPILE_MODEL at call time (dead module-level constant was a footgun).
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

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
    # REQ-434: key presence check moved into inference_provider._resolve,
    # which also handles non-OpenAI providers (raises if the configured
    # provider's key is missing). For the default compile-on-openai path
    # we still want a clear up-front error when key isn't set.
    compile_provider = os.getenv("COMPILE_PROVIDER", "openai").lower().strip()
    if compile_provider == "openai" and not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("OPENAI_API_KEY not set — cannot compile steps (LLM required)")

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

    # System/user message separation prevents prompt injection
    system_prompt = COMPILE_PROMPT.replace("\n\nTest case steps:\n{steps}\n", "")
    # REQ-434: route through provider dispatch — defaults to
    # openai/gpt-5.4 (COMPILE_PROVIDER/COMPILE_MODEL env vars).
    # REQ-043: 300s allows ~30-step test cases to compile; 30s
    # previously timed out on the demo survey (30 steps).
    resp = _provider_call_chat(
        "compile",
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Test case steps:\n{steps_text}"},
        ],
        timeout=300,
    )
    resp.raise_for_status()

    data = resp.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")

    # Log consumption
    usage = data.get("usage", {})
    from backend.audit import log_consumption
    log_consumption("compile", data.get("model", os.getenv("COMPILE_MODEL", "gpt-5.4")),
                    usage.get("total_tokens", 0))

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
