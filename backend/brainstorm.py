"""TestRobin ColdVault Brainstorm Integration — agent asks for help when stuck (TR-605).

When the orchestrator encounters repeated failures or low-confidence grounding,
it can ask ColdVault's brainstorm (multi-AI debate) for alternative approaches.
"""

import json
import logging
import os

import requests

logger = logging.getLogger("testrobin")

COLDVAULT_URL = os.getenv("COLDVAULT_URL", "https://coldvault.ai/api/v1")
COLDVAULT_API_KEY = os.getenv("COLDVAULT_API_KEY", "")

BRAINSTORM_PROMPT = """You are helping TestRobin, an AI test automation agent, solve a problem.

The agent is trying to execute a test step but keeps failing. Here's the context:

Step description: {step_description}
Target element: {target}
Action type: {action_type}
Error history: {error_history}
Application context: {app_context}

Suggest alternative approaches to accomplish this step. Consider:
1. Alternative ways to locate the target element
2. Alternative actions that achieve the same result
3. Workarounds for common UI automation issues
4. Whether a prerequisite step might be missing

Return a JSON object:
{{
  "suggestions": [
    {{
      "approach": "Description of the alternative approach",
      "action_type": "click|type|scroll|select|navigate|wait|verify",
      "target": "Alternative target description",
      "confidence": 0.0 to 1.0,
      "reasoning": "Why this might work"
    }}
  ],
  "analysis": "Brief analysis of why the original approach failed"
}}

No markdown — JSON only.
"""


def ask_brainstorm(
    step_description: str,
    target: str,
    action_type: str,
    error_history: list[str],
    app_context: str = "",
) -> dict:
    """Ask ColdVault brainstorm for help when stuck.

    Args:
        step_description: What the step is trying to do.
        target: The UI element that can't be found/interacted with.
        action_type: The action being attempted.
        error_history: List of error messages from failed attempts.
        app_context: Description of the application being tested.

    Returns:
        Dict with 'suggestions' list and 'analysis', or 'error'.
    """
    if not COLDVAULT_API_KEY:
        return _fallback_suggestions(step_description, target, action_type, error_history)

    try:
        return _brainstorm_via_api(
            step_description, target, action_type, error_history, app_context
        )
    except Exception as e:
        logger.warning("Brainstorm API failed, using fallback: %s", e)
        return _fallback_suggestions(step_description, target, action_type, error_history)


def _brainstorm_via_api(
    step_description: str,
    target: str,
    action_type: str,
    error_history: list[str],
    app_context: str,
) -> dict:
    """Call ColdVault brainstorm (debate mode) for suggestions."""
    prompt = BRAINSTORM_PROMPT.format(
        step_description=step_description,
        target=target,
        action_type=action_type,
        error_history="\n".join(f"- {e}" for e in error_history) or "None",
        app_context=app_context or "Unknown application",
    )

    resp = requests.post(
        f"{COLDVAULT_URL}/chat",
        headers={
            "Authorization": f"Bearer {COLDVAULT_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "messages": [{"role": "user", "content": prompt}],
            "model": "gemini-2.5-flash",
            "mode": "debate",
        },
        timeout=60,
    )
    resp.raise_for_status()

    data = resp.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")

    # Log consumption
    usage = data.get("usage", {})
    from backend.audit import log_consumption
    log_consumption("brainstorm", data.get("model", "gemini-2.5-flash"),
                    usage.get("total_tokens", 0))

    content = content.strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1]
        content = content.rsplit("```", 1)[0]

    result = json.loads(content)
    result["source"] = "brainstorm"
    return result


def _fallback_suggestions(
    step_description: str,
    target: str,
    action_type: str,
    error_history: list[str],
) -> dict:
    """Generate rule-based suggestions when API is unavailable."""
    suggestions = []
    errors_text = " ".join(error_history).lower()

    # Element not found → suggest alternative targets
    if "not_found" in errors_text or "element" in errors_text:
        suggestions.append({
            "approach": "Try a broader target description (e.g., parent container)",
            "action_type": action_type,
            "target": f"area near {target}",
            "confidence": 0.5,
            "reasoning": "Element might have a different label than expected",
        })
        suggestions.append({
            "approach": "Wait for page to fully load before interacting",
            "action_type": "wait",
            "target": target,
            "confidence": 0.4,
            "reasoning": "Element may not be rendered yet due to lazy loading",
        })

    # Timeout → suggest waiting or scrolling
    if "timeout" in errors_text:
        suggestions.append({
            "approach": "Scroll the page to make the target visible",
            "action_type": "scroll",
            "target": target,
            "confidence": 0.5,
            "reasoning": "Element might be below the visible viewport",
        })
        suggestions.append({
            "approach": "Increase wait time for slow-loading UI",
            "action_type": "wait",
            "target": "page load",
            "confidence": 0.4,
            "reasoning": "Application might be slow to respond",
        })

    # Click failed → suggest alternative click approach
    if action_type == "click":
        suggestions.append({
            "approach": "Try keyboard shortcut instead of clicking",
            "action_type": "type",
            "target": target,
            "confidence": 0.3,
            "reasoning": "Some UI elements respond better to keyboard events",
        })

    # Type failed → suggest clicking first
    if action_type == "type":
        suggestions.append({
            "approach": "Click the target field first, then type",
            "action_type": "click",
            "target": target,
            "confidence": 0.6,
            "reasoning": "Field might need focus before accepting input",
        })

    # Always suggest: try a different element description
    if not suggestions:
        suggestions.append({
            "approach": "Retry with a more specific target description",
            "action_type": action_type,
            "target": f"the {target} element",
            "confidence": 0.3,
            "reasoning": "Generic fallback — more context may help the grounding model",
        })

    return {
        "suggestions": suggestions,
        "analysis": f"Failed to {action_type} on '{target}' after {len(error_history)} attempts",
        "source": "fallback",
    }
