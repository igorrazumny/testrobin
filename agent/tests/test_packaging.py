"""Tests for packaging and auto-update (TR-508)."""

from unittest.mock import MagicMock, patch

from agent.packaging import AGENT_VERSION, check_for_update, get_agent_info


def test_agent_info_has_required_fields():
    info = get_agent_info()
    assert "version" in info
    assert "platform" in info
    assert "python_version" in info
    assert info["version"] == AGENT_VERSION


def test_check_update_no_update():
    """When backend returns same version, no update available."""
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "latest_version": AGENT_VERSION,
        "download_url": "",
    }
    mock_resp.raise_for_status = MagicMock()

    with patch("agent.packaging.requests.get", return_value=mock_resp):
        result = check_for_update("http://localhost:8000/ws/agent")
        assert result["update_available"] is False
        assert result["current_version"] == AGENT_VERSION


def test_check_update_available():
    """When backend returns newer version, update available."""
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "latest_version": "99.0.0",
        "download_url": "http://example.com/agent.exe",
        "release_notes": "New version",
    }
    mock_resp.raise_for_status = MagicMock()

    with patch("agent.packaging.requests.get", return_value=mock_resp):
        result = check_for_update("http://localhost:8000/ws/agent")
        assert result["update_available"] is True
        assert result["latest_version"] == "99.0.0"
        assert result["download_url"] == "http://example.com/agent.exe"


def test_check_update_network_error():
    """Network error returns graceful failure."""
    with patch("agent.packaging.requests.get", side_effect=Exception("timeout")):
        result = check_for_update("http://localhost:8000/ws/agent")
        assert result["update_available"] is False
        assert "error" in result


def test_agent_version_endpoint():
    """Backend /agent/version endpoint returns version info."""
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.get("/agent/version")
    assert r.status_code == 200
    data = r.json()
    assert "latest_version" in data
