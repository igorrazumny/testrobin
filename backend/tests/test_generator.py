"""Tests for test case generation from user requirements (TR-601)."""

import json
from unittest.mock import MagicMock, patch

from backend.generator import (
    _build_happy_case,
    _build_negative_case,
    _split_requirements,
    _validate_test_case,
    generate_test_cases,
)


# --- Requirement splitting ---


def test_split_numbered_requirements():
    text = "1. User can create a recipe\n2. User can edit a recipe\n3. User can delete a recipe"
    items = _split_requirements(text)
    assert len(items) == 3
    assert "create a recipe" in items[0]


def test_split_bullet_requirements():
    text = "- Enter material ID\n- Click save button\n- Verify confirmation"
    items = _split_requirements(text)
    assert len(items) == 3


def test_split_skips_headers():
    text = "# Requirements\n1. First requirement\n= Section =\n2. Second requirement"
    items = _split_requirements(text)
    assert len(items) == 2


def test_split_single_requirement():
    text = "The system should validate material IDs in format MAT-XXXXX"
    items = _split_requirements(text)
    assert len(items) == 1
    assert "material IDs" in items[0]


def test_split_skips_short_lines():
    text = "1. Real requirement here\nOK\n2. Another real requirement"
    items = _split_requirements(text)
    assert len(items) == 2


# --- Happy path generation ---


def test_happy_case_with_input():
    case = _build_happy_case(1, "Enter material ID in the field", True, False, False)
    assert case["category"] == "happy_path"
    assert len(case["steps"]) >= 2
    assert any("valid data" in s["description"].lower() for s in case["steps"])


def test_happy_case_with_navigation():
    case = _build_happy_case(1, "Navigate to recipe page", False, True, False)
    assert any("navigate" in s["description"].lower() for s in case["steps"])


def test_happy_case_with_button():
    case = _build_happy_case(1, "Click save button", False, False, True)
    assert any("submit" in s["description"].lower() or "save" in s["description"].lower()
               for s in case["steps"])


def test_happy_case_always_has_verify():
    case = _build_happy_case(1, "Simple requirement", False, False, False)
    assert any("verify" in s["description"].lower() for s in case["steps"])


# --- Negative case generation ---


def test_negative_case_with_input():
    case = _build_negative_case(1, "Enter valid material ID", True)
    assert case["category"] == "negative"
    assert any("invalid" in s["description"].lower() for s in case["steps"])


def test_negative_case_has_rejection_step():
    case = _build_negative_case(1, "Validate format", False)
    assert any("reject" in s["expected_result"].lower() for s in case["steps"])


# --- Rule-based generation ---


def test_rules_generates_happy_and_negative_for_input():
    result = generate_test_cases("Enter material ID in the input field")
    assert result["source"] == "rules"
    assert result["count"] >= 2
    categories = [c["category"] for c in result["test_cases"]]
    assert "happy_path" in categories
    assert "negative" in categories


def test_rules_generates_happy_only_for_navigation():
    result = generate_test_cases("Navigate to the recipe page")
    assert result["source"] == "rules"
    assert result["count"] >= 1
    categories = [c["category"] for c in result["test_cases"]]
    assert "happy_path" in categories


def test_rules_handles_multiple_requirements():
    text = "1. Enter material ID\n2. Click save button\n3. Navigate to overview"
    result = generate_test_cases(text)
    assert result["count"] >= 3


# --- Validation ---


def test_validate_test_case_normalizes():
    raw = {
        "title": "Test",
        "category": "happy_path",
        "steps": [{"description": "Do something"}],
    }
    validated = _validate_test_case(raw)
    assert validated["steps"][0]["step_number"] == 1
    assert validated["steps"][0]["expected_result"] == ""


def test_validate_unknown_category_defaults():
    raw = {"title": "Test", "category": "unknown", "steps": []}
    validated = _validate_test_case(raw)
    assert validated["category"] == "happy_path"


def test_validate_missing_title():
    raw = {"steps": [{"description": "step 1"}]}
    validated = _validate_test_case(raw)
    assert validated["title"] == "Untitled test case"


# --- Empty input ---


def test_empty_requirements_returns_error():
    result = generate_test_cases("")
    assert "error" in result
    assert result["test_cases"] == []


def test_whitespace_requirements_returns_error():
    result = generate_test_cases("   \n  ")
    assert "error" in result


# --- LLM path ---


def test_llm_generation():
    """When API key is set, uses LLM path."""
    llm_response = [
        {
            "title": "Create recipe - happy path",
            "category": "happy_path",
            "preconditions": "User logged in",
            "steps": [
                {"step_number": 1, "description": "Navigate to recipes", "expected_result": "Page loads"}
            ],
        }
    ]
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps(llm_response)}}]
    }
    mock_resp.raise_for_status = MagicMock()

    with patch("backend.generator.COLDVAULT_API_KEY", "test-key"), \
         patch("backend.generator.requests.post", return_value=mock_resp):
        result = generate_test_cases("User can create recipes")
        assert result["source"] == "llm"
        assert result["count"] == 1
        assert result["test_cases"][0]["title"] == "Create recipe - happy path"


def test_llm_fallback_on_error():
    """When LLM fails, falls back to rules."""
    with patch("backend.generator.COLDVAULT_API_KEY", "test-key"), \
         patch("backend.generator.requests.post", side_effect=Exception("API error")):
        result = generate_test_cases("Enter material ID in the field")
        assert result["source"] == "rules"
        assert result["count"] >= 1


def test_llm_strips_markdown_fences():
    """LLM response with markdown fences is handled."""
    llm_response = [{"title": "Test", "category": "happy_path", "steps": []}]
    content = f"```json\n{json.dumps(llm_response)}\n```"
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": content}}]
    }
    mock_resp.raise_for_status = MagicMock()

    with patch("backend.generator.COLDVAULT_API_KEY", "test-key"), \
         patch("backend.generator.requests.post", return_value=mock_resp):
        result = generate_test_cases("Some requirement")
        assert result["source"] == "llm"
        assert result["count"] == 1


# --- API endpoint ---


def test_generate_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.post("/test-cases/generate", json={"requirements": "Enter material ID in field"})
    assert r.status_code == 200
    data = r.json()
    assert "test_cases" in data
    assert data["count"] >= 1


def test_generate_endpoint_empty():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.post("/test-cases/generate", json={"requirements": ""})
    assert r.status_code == 200
    assert "error" in r.json()
