"""Tests for step compiler (rule-based fallback)."""

from backend.compiler import compile_steps


def _step(desc, expected="", data=None, num=1):
    return {"step_number": num, "description": desc, "expected_result": expected, "test_data": data}


def test_click_detection():
    steps = [_step("Click the Save button")]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "click"
    assert "save" in result[0]["target"].lower()


def test_type_detection():
    steps = [_step('Enter "MAT-12345" into Material ID field')]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "type"
    assert result[0]["value"] == "MAT-12345"


def test_type_with_test_data():
    steps = [_step("Enter material ID", data="MAT-99999")]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "type"
    assert result[0]["value"] == "MAT-99999"


def test_select_detection():
    steps = [_step('Select "Active" from Status dropdown')]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "select"
    assert result[0]["value"] == "Active"


def test_navigate_detection():
    steps = [_step("Navigate to the recipe management page")]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "navigate"


def test_verify_detection():
    steps = [_step("Verify the record is saved successfully")]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "verify"


def test_wait_detection():
    steps = [_step("Wait for page to load")]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "wait"


def test_clear_detection():
    steps = [_step("Clear the search field")]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "clear"


def test_scroll_detection():
    steps = [_step("Scroll to the bottom of the form")]
    result = compile_steps(steps)
    assert result[0]["action_type"] == "scroll"


def test_multiple_steps():
    steps = [
        _step("Navigate to recipe page", num=1),
        _step('Enter "Test Recipe" in Name field', num=2),
        _step("Click Save button", num=3),
        _step("Verify record saved", num=4),
    ]
    result = compile_steps(steps)
    assert len(result) == 4
    assert result[0]["action_type"] == "navigate"
    assert result[1]["action_type"] == "type"
    assert result[1]["value"] == "Test Recipe"
    assert result[2]["action_type"] == "click"
    assert result[3]["action_type"] == "verify"


def test_preserves_step_numbers():
    steps = [
        _step("Click A", num=1),
        _step("Click B", num=5),
    ]
    result = compile_steps(steps)
    assert result[0]["step_number"] == 1
    assert result[1]["step_number"] == 5


def test_compile_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    csv_content = 'description,expected_result\nClick Login,Page loads\nEnter "admin" in username,Field filled'
    r = client.post(
        "/test-cases/compile",
        files={"file": ("test.csv", csv_content, "text/csv")},
    )
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 2
    assert data["steps"][0]["action_type"] == "click"
    assert data["steps"][1]["action_type"] == "type"


def test_compile_steps_json_endpoint():
    """POST /test-cases/compile-steps compiles JSON steps directly."""
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    steps = [
        {"step_number": 1, "description": "Click Login button", "expected_result": "Page loads"},
        {"step_number": 2, "description": 'Enter "admin" in username', "expected_result": "Field filled"},
    ]
    r = client.post("/test-cases/compile-steps", json={"steps": steps})
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 2
    assert data["steps"][0]["action_type"] == "click"
    assert data["steps"][1]["action_type"] == "type"
