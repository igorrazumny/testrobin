"""Tests for screen capture module (TR-502)."""

import base64
import io
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image


def _make_mock_pyautogui():
    """Create mock pyautogui that returns a real PIL image."""
    mock = MagicMock()
    # Create a small real image for screenshot mock
    img = Image.new("RGB", (100, 50), color=(255, 0, 0))
    mock.screenshot.return_value = img
    mock.size.return_value = MagicMock(width=1920, height=1080)
    return mock


@pytest.fixture
def mock_pyautogui():
    mock = _make_mock_pyautogui()
    with patch.dict("sys.modules", {"pyautogui": mock}):
        yield mock


def test_capture_screen_returns_png_bytes(mock_pyautogui):
    from agent.capture import capture_screen

    data = capture_screen()
    assert isinstance(data, bytes)
    # Verify it's a valid PNG (starts with PNG magic bytes)
    assert data[:4] == b"\x89PNG"


def test_capture_screen_with_region(mock_pyautogui):
    from agent.capture import capture_screen

    data = capture_screen(region=(10, 20, 100, 50))
    assert isinstance(data, bytes)
    mock_pyautogui.screenshot.assert_called_once_with(region=(10, 20, 100, 50))


def test_capture_screen_b64(mock_pyautogui):
    from agent.capture import capture_screen_b64

    b64 = capture_screen_b64()
    assert isinstance(b64, str)
    # Verify it decodes to valid PNG
    decoded = base64.b64decode(b64)
    assert decoded[:4] == b"\x89PNG"


def test_capture_before_after(mock_pyautogui):
    from agent.capture import capture_before_after

    action_called = []

    def fake_action():
        action_called.append(True)

    result = capture_before_after(fake_action, delay_ms=10)

    assert len(action_called) == 1
    assert "before" in result
    assert "after" in result
    assert result["captured_at_before"] < result["captured_at_after"]
    # Both are valid base64 PNGs
    for key in ("before", "after"):
        decoded = base64.b64decode(result[key])
        assert decoded[:4] == b"\x89PNG"


def test_get_screen_size(mock_pyautogui):
    from agent.capture import get_screen_size

    w, h = get_screen_size()
    assert w == 1920
    assert h == 1080


def test_capture_full_screen_no_region(mock_pyautogui):
    from agent.capture import capture_screen

    capture_screen()
    mock_pyautogui.screenshot.assert_called_once_with(region=None)
