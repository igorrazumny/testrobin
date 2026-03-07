"""TestRobin Gap Analysis — identifies missing test coverage (TR-602).

Compares user requirements against existing test cases to find gaps.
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

GAP_PROMPT = """You are TestRobin, an AI test execution assistant for pharma manufacturing systems.

Analyze the requirements and existing test cases below. Identify gaps in test coverage.

Requirements:
{requirements}

Existing test cases:
{test_cases}

For each requirement, determine:
1. Is it covered by at least one test case? (fully/partially/not covered)
2. What specific scenarios are missing?
3. What additional test cases would close the gap?

Return ONLY a JSON object:
{{
  "coverage": [
    {{
      "requirement": "The requirement text",
      "status": "fully_covered" | "partially_covered" | "not_covered",
      "covered_by": ["Test case titles that cover this"],
      "missing_scenarios": ["Scenarios not tested"],
      "suggested_tests": [
        {{
          "title": "Suggested test case title",
          "category": "happy_path" | "negative" | "edge_case",
          "reason": "Why this test is needed"
        }}
      ]
    }}
  ],
  "summary": {{
    "total_requirements": 0,
    "fully_covered": 0,
    "partially_covered": 0,
    "not_covered": 0,
    "coverage_pct": 0
  }}
}}

No markdown, no explanation — JSON only.
"""


def analyze_gaps(requirements: str, test_cases: list[dict]) -> dict:
    """Analyze test coverage gaps between requirements and test cases.

    Args:
        requirements: Raw requirements text.
        test_cases: List of test case dicts (title, steps, category).

    Returns:
        Dict with 'coverage' (per-requirement analysis) and 'summary'.
    """
    if not requirements or not requirements.strip():
        return {"error": "Empty requirements text"}

    if COLDVAULT_API_KEY:
        try:
            return _analyze_via_llm(requirements, test_cases)
        except Exception as e:
            logger.warning("LLM gap analysis failed, falling back to rules: %s", e)

    return _analyze_via_rules(requirements, test_cases)


def _analyze_via_llm(requirements: str, test_cases: list[dict]) -> dict:
    """Use ColdVault API for gap analysis."""
    # Format test cases for prompt
    tc_text = "\n".join(
        f"- {tc.get('title', 'Untitled')} ({tc.get('category', 'unknown')}): "
        f"{len(tc.get('steps', []))} steps"
        for tc in test_cases
    ) if test_cases else "(no existing test cases)"

    prompt = GAP_PROMPT.format(requirements=requirements, test_cases=tc_text)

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

    content = content.strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1]
        content = content.rsplit("```", 1)[0]

    result = json.loads(content)
    result["source"] = "llm"
    return result


def _analyze_via_rules(requirements: str, test_cases: list[dict]) -> dict:
    """Rule-based gap analysis using keyword matching."""
    req_items = _split_requirements(requirements)
    coverage = []

    fully = 0
    partially = 0
    not_covered = 0

    for req in req_items:
        req_lower = req.lower()
        req_keywords = _extract_keywords(req_lower)

        # Find matching test cases by keyword overlap
        matches = []
        for tc in test_cases:
            tc_title = tc.get("title", "").lower()
            tc_steps_text = " ".join(
                s.get("description", "").lower() for s in tc.get("steps", [])
            )
            tc_text = f"{tc_title} {tc_steps_text}"
            tc_keywords = _extract_keywords(tc_text)

            overlap = req_keywords & tc_keywords
            if len(overlap) >= 2 or (len(req_keywords) <= 2 and overlap):
                matches.append(tc.get("title", "Untitled"))

        # Determine coverage status
        has_happy = any(
            tc.get("category") == "happy_path" for tc in test_cases
            if tc.get("title", "") in matches
        )
        has_negative = any(
            tc.get("category") == "negative" for tc in test_cases
            if tc.get("title", "") in matches
        )

        missing = []
        suggested = []

        if not matches:
            status = "not_covered"
            not_covered += 1
            missing.append("No test cases found for this requirement")
            suggested.append({
                "title": f"Test: {req[:60]}",
                "category": "happy_path",
                "reason": "No existing test coverage",
            })
        elif has_happy and has_negative:
            status = "fully_covered"
            fully += 1
        else:
            status = "partially_covered"
            partially += 1
            if not has_happy:
                missing.append("Missing happy path test")
                suggested.append({
                    "title": f"Happy path: {req[:60]}",
                    "category": "happy_path",
                    "reason": "No happy path test case found",
                })
            if not has_negative:
                has_input = any(kw in req_lower for kw in
                                ["enter", "input", "type", "field", "valid"])
                if has_input:
                    missing.append("Missing negative/validation test")
                    suggested.append({
                        "title": f"Negative: {req[:60]}",
                        "category": "negative",
                        "reason": "Input validation not tested with invalid data",
                    })

        coverage.append({
            "requirement": req,
            "status": status,
            "covered_by": matches,
            "missing_scenarios": missing,
            "suggested_tests": suggested,
        })

    total = len(req_items)
    coverage_pct = round(fully / total * 100) if total else 0

    return {
        "coverage": coverage,
        "summary": {
            "total_requirements": total,
            "fully_covered": fully,
            "partially_covered": partially,
            "not_covered": not_covered,
            "coverage_pct": coverage_pct,
        },
        "source": "rules",
    }


def _split_requirements(text: str) -> list[str]:
    """Split requirements text into individual items."""
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    items = []
    for line in lines:
        if line.startswith("#") or line.startswith("="):
            continue
        cleaned = re.sub(r"^\d+[\.\)]\s*", "", line)
        cleaned = re.sub(r"^[-*]\s*", "", cleaned).strip()
        if cleaned and len(cleaned) > 5:
            items.append(cleaned)
    if not items:
        items = [text.strip()]
    return items


def _extract_keywords(text: str) -> set[str]:
    """Extract meaningful keywords from text, filtering stop words."""
    stop_words = {
        "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
        "have", "has", "had", "do", "does", "did", "will", "would", "could",
        "should", "may", "might", "shall", "can", "to", "of", "in", "for",
        "on", "with", "at", "by", "from", "as", "into", "through", "during",
        "and", "or", "but", "if", "then", "that", "this", "it", "its",
        "not", "no", "nor", "so", "than", "too", "very", "just",
    }
    words = re.findall(r"[a-z]+", text.lower())
    return {w for w in words if w not in stop_words and len(w) > 2}
