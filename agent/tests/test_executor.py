"""Tests for action executor (TR-504)."""

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def mock_pyautogui():
    """Mock pyautogui to prevent actual mouse/keyboard actions."""
    mock = MagicMock()
    mock.size.return_value = MagicMock(width=1920, height=1080)
    with patch.dict("sys.modules", {"pyautogui": mock}):
        yield mock


def test_click_action(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "click", "x": 100, "y": 200},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "done"
    assert result["x"] == 100
    assert result["y"] == 200
    mock_pyautogui.click.assert_called_once_with(x=100, y=200, button="left", clicks=1)


def test_click_right_button(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "click", "x": 50, "y": 50, "button": "right"},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "done"
    mock_pyautogui.click.assert_called_once_with(x=50, y=50, button="right", clicks=1)


def test_click_out_of_bounds(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "click", "x": 2000, "y": 100},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "error"
    assert "outside screen" in result["error"]
    mock_pyautogui.click.assert_not_called()


def test_click_negative_coords(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "click", "x": -10, "y": 100},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "error"
    assert "Negative" in result["error"]


def test_type_action(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "type", "text": "hello"},
    )
    assert result["status"] == "done"
    assert result["chars"] == 5
    mock_pyautogui.typewrite.assert_called_once_with("hello", interval=0.02)


def test_type_with_click_first(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "type", "text": "test", "x": 100, "y": 200},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "done"
    mock_pyautogui.click.assert_called_once_with(x=100, y=200)


def test_type_empty_text(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action({"action_type": "type", "text": ""})
    assert result["status"] == "error"
    assert "requires 'text'" in result["error"]


def test_clear_action(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "clear", "x": 100, "y": 200},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "done"
    mock_pyautogui.click.assert_called_once_with(x=100, y=200, clicks=3)
    mock_pyautogui.press.assert_called_once_with("delete")


def test_scroll_down(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "scroll", "direction": "down", "amount": 5},
    )
    assert result["status"] == "done"
    mock_pyautogui.scroll.assert_called_once_with(-5)


def test_scroll_up(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "scroll", "direction": "up", "amount": 3},
    )
    assert result["status"] == "done"
    mock_pyautogui.scroll.assert_called_once_with(3)


def test_wait_action(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "wait", "duration_ms": 100},
    )
    assert result["status"] == "done"
    assert result["duration_ms"] == 100


def test_wait_capped_at_30s(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "wait", "duration_ms": 60000},
    )
    assert result["status"] == "done"
    assert result["duration_ms"] == 30000


def test_navigate_noop(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action({"action_type": "navigate"})
    assert result["status"] == "done"
    assert "no-op" in result["detail"]


def test_verify_noop(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action({"action_type": "verify"})
    assert result["status"] == "done"


def test_unknown_action(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action({"action_type": "fly"})
    assert result["status"] == "error"
    assert "Unknown" in result["error"]


def test_select_action(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "select", "x": 100, "y": 200, "value": "Option A"},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "done"
    assert result["value"] == "Option A"


def test_select_missing_value(mock_pyautogui):
    from agent.executor import execute_action

    result = execute_action(
        {"action_type": "select", "x": 100, "y": 200, "value": ""},
        screen_size=(1920, 1080),
    )
    assert result["status"] == "error"
    assert "requires 'value'" in result["error"]
