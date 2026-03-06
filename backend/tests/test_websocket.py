"""Tests for WebSocket bridge and health endpoint."""

from fastapi.testclient import TestClient

from backend.main import active_connections, app

client = TestClient(app)


def test_health_endpoint():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["service"] == "testrobin"
    assert "connections" in body


def test_websocket_register():
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "register", "session_id": "test-ws-001"})
        resp = ws.receive_json()
        assert resp["type"] == "registered"
        assert resp["session_id"] == "test-ws-001"
        # Connection should be tracked
        assert "test-ws-001" in active_connections
    # After disconnect, connection should be removed
    assert "test-ws-001" not in active_connections


def test_websocket_dom_state():
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "register", "session_id": "test-ws-002"})
        ws.receive_json()  # consume register response
        ws.send_json({
            "type": "dom_state",
            "data": {"elementCount": 42, "url": "https://pkm.example.com"},
        })
        # No response expected — server logs only (consumed by orchestrator later)


def test_websocket_action_result():
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "register", "session_id": "test-ws-003"})
        ws.receive_json()
        ws.send_json({
            "type": "action_result",
            "step": 1,
            "data": {"status": "done", "action_type": "click"},
        })


def test_websocket_unknown_message():
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "register", "session_id": "test-ws-004"})
        ws.receive_json()
        ws.send_json({"type": "unknown_type", "data": {}})


def test_health_shows_connection_count():
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "register", "session_id": "test-ws-005"})
        ws.receive_json()
        r = client.get("/health")
        assert r.json()["connections"] >= 1
