"""Tests for test case gap analysis (TR-602)."""

import json
from unittest.mock import MagicMock, patch

from backend.gap_analysis import (
    _extract_keywords,
    _split_requirements,
    analyze_gaps,
)


# --- Keyword extraction ---


def test_extract_keywords_filters_stop_words():
    keywords = _extract_keywords("the user can enter a material id in the field")
    assert "the" not in keywords
    assert "material" in keywords
    assert "enter" in keywords
    assert "field" in keywords


def test_extract_keywords_short_words():
    keywords = _extract_keywords("go to id")
    assert "go" not in keywords  # too short (2 chars)
    assert "to" not in keywords  # stop word


# --- Requirement splitting ---


def test_split_requirements():
    text = "1. Enter material ID\n2. Click save\n3. Verify result"
    items = _split_requirements(text)
    assert len(items) == 3


# --- Gap analysis with no test cases ---


def test_all_gaps_when_no_tests():
    result = analyze_gaps("1. Enter material ID\n2. Click save button", [])
    assert result["source"] == "rules"
    assert result["summary"]["not_covered"] == 2
    assert result["summary"]["coverage_pct"] == 0
    assert len(result["coverage"]) == 2
    for item in result["coverage"]:
        assert item["status"] == "not_covered"
        assert len(item["suggested_tests"]) >= 1


# --- Gap analysis with full coverage ---


def test_full_coverage():
    requirements = "Enter material ID in the field"
    test_cases = [
        {"title": "Happy path: Enter material ID in the field",
         "category": "happy_path",
         "steps": [{"description": "Enter valid material ID in the field"}]},
        {"title": "Negative: Enter material ID in the field",
         "category": "negative",
         "steps": [{"description": "Enter invalid material ID in the field"}]},
    ]
    result = analyze_gaps(requirements, test_cases)
    assert result["summary"]["fully_covered"] == 1
    assert result["summary"]["coverage_pct"] == 100


# --- Partial coverage ---


def test_partial_coverage_missing_negative():
    requirements = "Enter material ID in the input field"
    test_cases = [
        {"title": "Happy path: Enter material ID in the input field",
         "category": "happy_path",
         "steps": [{"description": "Enter valid material ID in the input field"}]},
    ]
    result = analyze_gaps(requirements, test_cases)
    assert result["summary"]["partially_covered"] == 1
    assert any("negative" in s["category"]
               for item in result["coverage"]
               for s in item["suggested_tests"])


# --- Multiple requirements mixed coverage ---


def test_mixed_coverage():
    requirements = "1. Enter material ID in field\n2. Navigate to overview page"
    test_cases = [
        {"title": "Happy path: Enter material ID in field",
         "category": "happy_path",
         "steps": [{"description": "Enter valid material ID in field"}]},
        {"title": "Negative: Enter material ID in field",
         "category": "negative",
         "steps": [{"description": "Enter invalid material ID in field"}]},
    ]
    result = analyze_gaps(requirements, test_cases)
    assert result["summary"]["fully_covered"] == 1
    assert result["summary"]["not_covered"] == 1


# --- Empty input ---


def test_empty_requirements():
    result = analyze_gaps("", [])
    assert "error" in result


# --- LLM path ---


def test_llm_gap_analysis():
    llm_response = {
        "coverage": [
            {
                "requirement": "Enter material ID",
                "status": "not_covered",
                "covered_by": [],
                "missing_scenarios": ["No test exists"],
                "suggested_tests": [{"title": "Test material ID", "category": "happy_path",
                                     "reason": "Missing"}],
            }
        ],
        "summary": {
            "total_requirements": 1, "fully_covered": 0,
            "partially_covered": 0, "not_covered": 1, "coverage_pct": 0,
        },
    }
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps(llm_response)}}]
    }
    mock_resp.raise_for_status = MagicMock()

    with patch("backend.gap_analysis.COLDVAULT_API_KEY", "test-key"), \
         patch("backend.gap_analysis.requests.post", return_value=mock_resp):
        result = analyze_gaps("Enter material ID", [])
        assert result["source"] == "llm"
        assert result["summary"]["not_covered"] == 1


def test_llm_fallback_on_error():
    with patch("backend.gap_analysis.COLDVAULT_API_KEY", "test-key"), \
         patch("backend.gap_analysis.requests.post", side_effect=Exception("API error")):
        result = analyze_gaps("Enter material ID in the field", [])
        assert result["source"] == "rules"


# --- API endpoint ---


def test_gaps_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.post("/test-cases/gaps", json={
        "requirements": "Enter material ID in the field",
        "test_cases": [],
    })
    assert r.status_code == 200
    data = r.json()
    assert "coverage" in data
    assert "summary" in data
