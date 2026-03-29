"""TestRobin Test Case Generator — converts user requirements into executable test cases (TR-601).

Takes natural language requirements (e.g., "The recipe form should validate material IDs")
and generates structured test cases with steps, expected results, and test data.
Uses ColdVault LLM API with rule-based fallback.
"""

import json
import logging
import os
import re

import requests

logger = logging.getLogger("testrobin")

COLDVAULT_URL = os.getenv("COLDVAULT_URL", "https://coldvault.ai/api/v1")
COLDVAULT_API_KEY = os.getenv("COLDVAULT_API_KEY", "")

GENERATE_PROMPT = """You are TestRobin, an AI test execution assistant for pharma manufacturing systems.

Given user requirements, generate structured test cases with executable steps.

Requirements:
{requirements}

For EACH requirement, generate test cases covering:
- Happy path (valid input, expected success)
- Negative case (invalid input, expected error/rejection)
- Edge case (boundary values, empty input, special characters)

Output format — return ONLY a JSON array of test case objects:
[
  {{
    "title": "Test case title",
    "category": "happy_path" | "negative" | "edge_case",
    "preconditions": "What must be true before test starts",
    "steps": [
      {{
        "step_number": 1,
        "description": "What to do (imperative, specific)",
        "expected_result": "What should happen",
        "test_data": "Concrete value or null"
      }}
    ]
  }}
]

Rules:
- Steps must be concrete and actionable (click, type, navigate, verify)
- Use specific test data values, not placeholders
- Expected results must be observable (visible message, state change, navigation)
- Each test case should be independent (can run alone)
- No markdown, no explanation — JSON array only
"""


def generate_test_cases(requirements: str) -> dict:
    """Generate test cases from user requirements text.

    Returns dict with 'test_cases' list and 'source' ('llm' or 'rules').
    Each test case has: title, category, preconditions, steps[].
    """
    if not requirements or not requirements.strip():
        return {"error": "Empty requirements text", "test_cases": []}

    if COLDVAULT_API_KEY:
        try:
            cases = _generate_via_llm(requirements)
            return {"test_cases": cases, "source": "llm", "count": len(cases)}
        except Exception as e:
            logger.warning("LLM generation failed, falling back to rules: %s", e)

    cases = _generate_via_rules(requirements)
    return {"test_cases": cases, "source": "rules", "count": len(cases)}


def _generate_via_llm(requirements: str) -> list[dict]:
    """Use ColdVault API to generate test cases from requirements."""
    prompt = GENERATE_PROMPT.format(requirements=requirements)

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
        timeout=60,
    )
    resp.raise_for_status()

    data = resp.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")

    # Log consumption
    usage = data.get("usage", {})
    from backend.audit import log_consumption
    log_consumption("generate", data.get("model", "gemini-2.5-flash"),
                    usage.get("total_tokens", 0))

    # Strip markdown fences if present
    content = content.strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1]
        content = content.rsplit("```", 1)[0]

    cases = json.loads(content)
    if not isinstance(cases, list):
        raise ValueError("LLM returned non-list response")

    return [_validate_test_case(c) for c in cases]


def _generate_via_rules(requirements: str) -> list[dict]:
    """Rule-based fallback: extract requirements and generate basic test cases.

    Splits requirements into individual items, then generates happy/negative
    test cases for each using keyword analysis.
    """
    items = _split_requirements(requirements)
    cases = []

    for i, req in enumerate(items, 1):
        req_lower = req.lower()

        # Detect requirement type for smarter generation
        has_input = any(kw in req_lower for kw in
                        ["enter", "input", "type", "field", "form", "fill"])
        has_validation = any(kw in req_lower for kw in
                             ["valid", "check", "verify", "must", "should", "format"])
        has_navigation = any(kw in req_lower for kw in
                             ["navigate", "open", "go to", "page", "screen", "menu"])
        has_button = any(kw in req_lower for kw in
                         ["click", "button", "submit", "save", "press"])

        # Happy path
        happy = _build_happy_case(i, req, has_input, has_navigation, has_button)
        cases.append(happy)

        # Negative case (only if input/validation detected)
        if has_input or has_validation:
            negative = _build_negative_case(i, req, has_input)
            cases.append(negative)

    return cases


def _split_requirements(text: str) -> list[str]:
    """Split requirements text into individual requirement items."""
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    items = []

    for line in lines:
        # Skip headers
        if line.startswith("#") or line.startswith("="):
            continue

        # Remove numbering prefixes
        cleaned = re.sub(r"^\d+[\.\)]\s*", "", line)
        cleaned = re.sub(r"^[-*]\s*", "", cleaned)
        cleaned = cleaned.strip()

        if cleaned and len(cleaned) > 5:
            items.append(cleaned)

    # If no items found, treat entire text as single requirement
    if not items:
        items = [text.strip()]

    return items


def _build_happy_case(idx: int, requirement: str,
                      has_input: bool, has_nav: bool, has_button: bool) -> dict:
    """Build a happy-path test case from a requirement."""
    steps = []
    step_num = 1

    if has_nav:
        steps.append({
            "step_number": step_num,
            "description": f"Navigate to the relevant page for: {requirement}",
            "expected_result": "Page loads successfully",
            "test_data": None,
        })
        step_num += 1

    if has_input:
        steps.append({
            "step_number": step_num,
            "description": f"Enter valid data as required: {requirement}",
            "expected_result": "Input accepted without error",
            "test_data": "valid-test-data-001",
        })
        step_num += 1

    if has_button:
        steps.append({
            "step_number": step_num,
            "description": "Click the submit/save button",
            "expected_result": "Action completes successfully",
            "test_data": None,
        })
        step_num += 1

    steps.append({
        "step_number": step_num,
        "description": f"Verify the expected outcome: {requirement}",
        "expected_result": "Requirement is satisfied",
        "test_data": None,
    })

    return {
        "title": f"Happy path: {requirement[:80]}",
        "category": "happy_path",
        "preconditions": "User is logged in with appropriate permissions",
        "steps": steps,
    }


def _build_negative_case(idx: int, requirement: str, has_input: bool) -> dict:
    """Build a negative test case from a requirement."""
    steps = []
    step_num = 1

    if has_input:
        steps.append({
            "step_number": step_num,
            "description": f"Enter invalid data for: {requirement}",
            "expected_result": "Validation error displayed",
            "test_data": "INVALID-DATA-###",
        })
        step_num += 1

    steps.append({
        "step_number": step_num,
        "description": "Attempt to proceed with invalid data",
        "expected_result": "System rejects the action with clear error message",
        "test_data": None,
    })

    return {
        "title": f"Negative: {requirement[:80]}",
        "category": "negative",
        "preconditions": "User is logged in with appropriate permissions",
        "steps": steps,
    }


def _validate_test_case(case: dict) -> dict:
    """Validate and normalize a test case from LLM output."""
    valid_categories = {"happy_path", "negative", "edge_case"}
    category = case.get("category", "happy_path")
    if category not in valid_categories:
        category = "happy_path"

    steps = []
    for i, step in enumerate(case.get("steps", []), 1):
        steps.append({
            "step_number": step.get("step_number", i),
            "description": step.get("description", ""),
            "expected_result": step.get("expected_result", ""),
            "test_data": step.get("test_data"),
        })

    return {
        "title": case.get("title", "Untitled test case"),
        "category": category,
        "preconditions": case.get("preconditions", ""),
        "steps": steps,
    }
