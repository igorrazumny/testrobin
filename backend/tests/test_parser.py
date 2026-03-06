"""Tests for document parser."""

import json

from backend.parser import parse_test_case


def test_parse_csv():
    csv_content = """step_number,description,expected_result,test_data
1,Navigate to recipe page,Recipe page loads,
2,Enter material ID,Field populated,MAT-12345
3,Click Save,Record saved successfully,"""
    result = parse_test_case(csv_content, "test.csv")
    assert len(result["steps"]) == 3
    assert result["steps"][0]["description"] == "Navigate to recipe page"
    assert result["steps"][1]["test_data"] == "MAT-12345"
    assert result["steps"][2]["expected_result"] == "Record saved successfully"


def test_parse_csv_flexible_columns():
    csv_content = """#,action,expected,value
1,Click Login button,Login form appears,
2,Type username,Field filled,admin"""
    result = parse_test_case(csv_content, "test.csv")
    assert len(result["steps"]) == 2
    assert result["steps"][0]["description"] == "Click Login button"
    assert result["steps"][1]["test_data"] == "admin"


def test_parse_json_with_steps():
    data = {
        "title": "Recipe Creation Test",
        "steps": [
            {"description": "Open recipe form", "expected_result": "Form loads"},
            {"description": "Enter name", "expected_result": "Name filled", "test_data": {"name": "Test Recipe"}},
        ]
    }
    result = parse_test_case(json.dumps(data), "test.json")
    assert result["title"] == "Recipe Creation Test"
    assert len(result["steps"]) == 2
    assert result["steps"][1]["test_data"] == {"name": "Test Recipe"}


def test_parse_json_flat_list():
    data = [
        {"description": "Step one"},
        {"description": "Step two"},
    ]
    result = parse_test_case(json.dumps(data), "test.json")
    assert len(result["steps"]) == 2
    assert result["steps"][0]["step_number"] == 1


def test_parse_json_string_steps():
    data = {
        "title": "Simple Test",
        "steps": ["Click Login", "Enter password", "Click Submit"]
    }
    result = parse_test_case(json.dumps(data), "test.json")
    assert len(result["steps"]) == 3
    assert result["steps"][0]["description"] == "Click Login"


def test_parse_text_numbered():
    text = """1. Navigate to the recipe management page
2. Click on Create New Recipe
3. Enter recipe name as Test Recipe
4. Click Save"""
    result = parse_test_case(text, "test.txt")
    assert len(result["steps"]) == 4
    assert result["steps"][0]["step_number"] == 1
    assert result["steps"][2]["description"] == "Enter recipe name as Test Recipe"


def test_parse_text_step_prefix():
    text = """Step 1: Open browser
Step 2: Navigate to PKM
Step 3: Login with credentials"""
    result = parse_test_case(text, "test.txt")
    assert len(result["steps"]) == 3
    assert result["steps"][0]["step_number"] == 1
    assert result["steps"][1]["description"] == "Navigate to PKM"


def test_parse_text_bullets():
    text = """- Open the application
- Click on Settings
- Change theme to dark
- Save changes"""
    result = parse_test_case(text, "test.txt")
    assert len(result["steps"]) == 4
    assert result["steps"][0]["description"] == "Open the application"


def test_parse_text_skips_headers():
    text = """# Test Case: Recipe Validation
1. Open recipe page
2. Verify fields"""
    result = parse_test_case(text, "test.txt")
    assert len(result["steps"]) == 2


def test_upload_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    csv_content = "description,expected_result\nClick Login,Login page shown\nEnter password,Field filled"
    r = client.post(
        "/test-cases/upload",
        files={"file": ("test.csv", csv_content, "text/csv")},
    )
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 2
    assert data["source_file"] == "test.csv"
