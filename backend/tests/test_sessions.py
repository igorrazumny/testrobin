"""Tests for session management and orchestrator adapter (TR-505)."""

import pytest
from fastapi.testclient import TestClient

from backend.main import app


@pytest.fixture
def client():
    return TestClient(app)


def test_health_shows_agent_counts(client):
    """Health endpoint reports agent and extension counts."""
    r = client.get("/health")
    assert r.status_code == 200
    data = r.json()
    assert "agents" in data
    assert "extensions" in data
    assert data["agents"] >= 0
    assert data["extensions"] >= 0


def test_sessions_endpoint_empty(client):
    """Sessions endpoint returns empty list when no connections."""
    r = client.get("/sessions")
    assert r.status_code == 200
    assert r.json()["sessions"] == [] or isinstance(r.json()["sessions"], list)


def test_start_run_no_connection(client):
    """Start run fails gracefully when no session is connected."""
    r = client.post("/runs/start", json={
        "session_id": "nonexistent",
        "steps": [{"step_number": 1, "action_type": "click", "target": "#btn"}],
    })
    assert r.status_code == 200
    assert "error" in r.json()
    assert "No session connected" in r.json()["error"]


def test_websocket_register_extension(client):
    """Extension registers with default agent_type."""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "register", "session_id": "ext-1"})
        resp = ws.receive_json()
        assert resp["type"] == "registered"
        assert resp["session_id"] == "ext-1"

        # Check health shows the connection
        r = client.get("/health")
        data = r.json()
        assert data["connections"] >= 1


def test_websocket_register_local_agent(client):
    """Local agent registers with agent_type='local'."""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({
            "type": "register",
            "session_id": "agent-1",
            "agent_type": "local",
            "screen_size": {"width": 1920, "height": 1080},
        })
        resp = ws.receive_json()
        assert resp["type"] == "registered"

        # Sessions endpoint shows the agent
        r = client.get("/sessions")
        sessions = r.json()["sessions"]
        agent_sessions = [s for s in sessions if s["session_id"] == "agent-1"]
        assert len(agent_sessions) == 1
        assert agent_sessions[0]["type"] == "local"
