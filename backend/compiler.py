"""TestRobin Step Compiler — converts parsed test steps into executable actions via LLM."""

import hashlib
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

# REQ-434: module-level OPENAI_API_KEY and COMPILE_MODEL constants both
# removed. compiler now reads os.getenv at call time so the
# env-var path is hermetic for tests; inference_provider._resolve handles
# missing-key validation across all providers loudly.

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


# REQ-448: bump on every breaking schema /
# prompt change so stale cache entries from an earlier code version
# can't replay outdated compiled plans against the current orchestrator.
# Concat into the hash input so REQ-447 prompt diet vs full prompt
# doesn't share entries.
_CACHE_SCHEMA_VERSION = "v2026-05-26-req447"


def _cache_key(parsed_steps: list[dict]) -> str:
    """REQ-438: hash the post-merge parsed_steps (canonicalized JSON) so
    cosmetic whitespace differences in the source script don't bust the
    cache. Hashing AFTER _merge_parsed_pairs means click+type-merged
    scripts and the original would-be-merged scripts produce the same
    key — correct, since the LLM input is identical in both cases.

    REQ-448: schema-version included in the hash so cache entries from
    pre-REQ-447 code don't replay outdated compiled plans.
    """
    canonical = json.dumps(parsed_steps, sort_keys=True, ensure_ascii=False)
    versioned = f"{_CACHE_SCHEMA_VERSION}\n{canonical}"
    return hashlib.sha256(versioned.encode("utf-8")).hexdigest()


def _current_compile_model() -> str:
    """Match the model name inference_provider._resolve will pick. For the
    default openai path that's gpt-5.4; for redpill/dashscope users
    explicitly set COMPILE_MODEL."""
    return os.getenv("COMPILE_MODEL", "gpt-5.4")


def _cache_lookup(script_hash: str, compile_model: str):
    """REQ-438: return cached compiled_json or None. Fails silently on
    DB errors — the cache is a perf optimization, not a correctness
    requirement. Logs MISS/HIT/ERROR for visibility."""
    try:
        from backend.db import _get_session_factory
        from backend.db.models import CompileCache
        with _get_session_factory()() as session:
            row = session.get(CompileCache, (script_hash, compile_model))
            if row is None:
                logger.info("compile_cache MISS hash=%s model=%s",
                            script_hash[:12], compile_model)
                return None
            logger.info("compile_cache HIT hash=%s model=%s age=%s",
                        script_hash[:12], compile_model, row.created_at)
            return row.compiled_json
    except Exception as exc:
        logger.warning("compile_cache lookup failed (%s) — falling back to LLM",
                       type(exc).__name__)
        return None


def _cache_store(script_hash: str, compile_model: str, compiled: list[dict]):
    """REQ-438: write compiled output to the cache. Failures logged but
    not raised — the LLM call already succeeded, we just lose the cache
    optimization for next time."""
    try:
        from backend.db import _get_session_factory
        from backend.db.models import CompileCache
        with _get_session_factory()() as session:
            row = CompileCache(
                script_hash=script_hash,
                compile_model=compile_model,
                compiled_json=compiled,
            )
            session.merge(row)  # idempotent insert-or-update on PK
            session.commit()
            logger.info("compile_cache STORE hash=%s model=%s entries=%d",
                        script_hash[:12], compile_model, len(compiled))
    except Exception as exc:
        logger.warning("compile_cache store failed (%s) — next run will recompile",
                       type(exc).__name__)


def compile_steps(parsed_steps: list[dict]) -> list[dict]:
    """Compile parsed test steps into executable action-intent objects.

    Uses OpenAI API to interpret human-written steps and produce
    structured action objects that the orchestrator can execute.
    Raises RuntimeError if LLM is unavailable — entire pipeline requires LLM.

    REQ-438: cached in Cloud SQL by SHA-256 of the post-merge parsed_steps +
    current compile_model. Cache HIT skips the LLM call entirely; MISS
    runs the LLM and writes the result. Per-hash entries never evicted.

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

    # REQ-438: cache hit short-circuits the LLM call.
    script_hash = _cache_key(parsed_steps)
    compile_model = _current_compile_model()
    cached = _cache_lookup(script_hash, compile_model)
    if cached is not None:
        # Re-validate in case the cache contains a malformed entry from a
        # bad schema migration or older code version. Validation is cheap.
        try:
            return _attach_user_descriptions(
                [_validate_compiled_step(i + 1, s) for i, s in enumerate(cached)],
                parsed_steps)
        except Exception as exc:
            logger.warning("compile_cache HIT but validation failed (%s) — "
                           "ignoring cache and recompiling", exc)

    try:
        compiled = _compile_via_llm(parsed_steps)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"LLM compilation failed: {exc}") from exc

    # REQ-438: store on miss. Failures here don't abort the compile. Store the PURE
    # compiled output (without the editor description) so the cache stays a function of the
    # LLM result only; the description is re-attached at read time below.
    _cache_store(script_hash, compile_model, compiled)
    return _attach_user_descriptions(compiled, parsed_steps)


def _attach_user_descriptions(compiled: list[dict], parsed_steps: list[dict]) -> list[dict]:
    """REQ-571: carry the user's ORIGINAL step text (the parser `description` written in the
    script editor) onto each compiled step BY INDEX, under the DISPLAY-ONLY key `user_text`,
    so the run report can show the user's own wording instead of the compiled `intent` (which
    keeps the full URL for execution).

    CRITICAL — uses `user_text`, NOT `description`: the agent's step-instruction fallback
    (agent_orchestrator.py, when there's no raw script_text) reads `s.get("description",
    s.get("intent"))` — description FIRST. Writing the user's SHORT text to `description` on a
    compiled step would make a navigate step execute "Open the form" WITHOUT its URL. A
    distinct display key is invisible to that path, so execution is unchanged.

    Done at read time on BOTH the cache-hit and fresh paths → no LLM/prompt change, no cache
    bump, no recompile. Compile is 1:1 with the post-merge parsed_steps (the prompt mandates
    one object per step); the index guard degrades gracefully if that ever drifts. Returns NEW
    dicts — never mutates the input steps — so a cached blob held in memory stays pristine."""
    out = []
    for i, step in enumerate(compiled):
        if i < len(parsed_steps):
            out.append({**step, "user_text": parsed_steps[i].get("description", "")})
        else:
            out.append(step)
    return out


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
