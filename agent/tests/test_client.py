"""Tests for agent WebSocket client (TR-501)."""

import json
from unittest.mock import MagicMock, patch, call

import pytest


@pytest.fixture
def mock_deps():
    """Mock pyautogui and websocket to prevent real connections."""
    mock_pyautogui = MagicMock()
    mock_pyautogui.size.return_value = MagicMock(width=1920, height=1080)
    mock_pyautogui.screenshot.return_value = MagicMock()

    # Mock PIL Image save to produce minimal PNG
    def fake_save(buf, format="PNG"):
        buf.write(b"\x89PNG\r\n\x1a\nfake")

    mock_pyautogui.screenshot.return_value.save = fake_save

    mock_ws_mod = MagicMock()
    mock_ws = MagicMock()
    mock_ws_mod.create_connection.return_value = mock_ws

    with patch.dict("sys.modules", {
        "pyautogui": mock_pyautogui,
        "websocket": mock_ws_mod,
    }):
        yield mock_pyautogui, mock_ws_mod, mock_ws


def test_agent_registers_on_connect(mock_deps):
    mock_pyautogui, mock_ws_mod, mock_ws = mock_deps

    # Simulate: register OK, then disconnect
    mock_ws.recv.side_effect = [
        json.dumps({"type": "registered", "session_id": "test-agent"}),
        ConnectionError("disconnected"),
    ]

    from agent.client import run_agent

    # Run agent — it will connect, register, then hit ConnectionError and reconnect loop
    # We break after first iteration by raising KeyboardInterrupt on second connect
    mock_ws_mod.create_connection.side_effect = [
        mock_ws,
        KeyboardInterrupt,
    ]

    run_agent(backend_url="ws://test:8000/ws", agent_id="test-agent")

    # Verify registration message was sent
    sent = json.loads(mock_ws.send.call_args_list[0][0][0])
    assert sent["type"] == "register"
    assert sent["session_id"] == "test-agent"
    assert sent["agent_type"] == "local"


def test_agent_handles_ping(mock_deps):
    mock_pyautogui, mock_ws_mod, mock_ws = mock_deps

    mock_ws.recv.side_effect = [
        json.dumps({"type": "registered", "session_id": "a1"}),
        json.dumps({"type": "ping"}),
        KeyboardInterrupt,
    ]
    mock_ws_mod.create_connection.return_value = mock_ws

    from agent.client import run_agent
    run_agent(backend_url="ws://test:8000/ws", agent_id="a1")

    # Second send should be pong
    pong = json.loads(mock_ws.send.call_args_list[1][0][0])
    assert pong["type"] == "pong"


def test_agent_handles_execute_action(mock_deps):
    mock_pyautogui, mock_ws_mod, mock_ws = mock_deps

    mock_ws.recv.side_effect = [
        json.dumps({"type": "registered", "session_id": "a1"}),
        json.dumps({
            "type": "execute_action",
            "step": 1,
            "action": {"action_type": "wait", "duration_ms": 10},
        }),
        KeyboardInterrupt,
    ]
    mock_ws_mod.create_connection.return_value = mock_ws

    from agent.client import run_agent
    run_agent(backend_url="ws://test:8000/ws", agent_id="a1")

    # Third send should be action_result (first=register, second=action_result)
    result_msg = json.loads(mock_ws.send.call_args_list[1][0][0])
    assert result_msg["type"] == "action_result"
    assert result_msg["step"] == 1
    assert result_msg["data"]["status"] == "done"
    assert "evidence" in result_msg["data"]


def test_main_entry_point():
    """Verify __main__.py has a main function."""
    from agent.__main__ import main
    assert callable(main)
