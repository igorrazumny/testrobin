"""REQ-578: a run survives a transient WebSocket drop. A reconnect under the same session name keeps the
session's queue, which the run holds, and an old connection's cleanup never removes a newer one's entries.
Without a database, every login is the dev user.
"""
import time

from fastapi.testclient import TestClient

from backend.main import active_connections, app, session_queues, session_types

client = TestClient(app)
RESULT = {"type": "action_result", "step": 1, "data": {"status": "done", "action_type": "click"}}


def register(ws, name):
    ws.send_json({"type": "register", "session_id": name})
    return ws.receive_json()


def wait_until(check, seconds=2.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return check()


def test_an_overlapping_reconnect_keeps_the_session_and_the_runs_queue():
    old_cm = client.websocket_connect("/ws")
    old = old_cm.__enter__()
    assert register(old, "s-overlap")["type"] == "registered"
    queue = session_queues["s-overlap"]  # what a run started now would hold
    with client.websocket_connect("/ws") as new:
        assert register(new, "s-overlap")["type"] == "registered"
        old_cm.__exit__(None, None, None)  # the old connection closes while the new one is open
        assert "s-overlap" in active_connections and session_types["s-overlap"] == "extension"
        assert session_queues["s-overlap"] is queue
        new.send_json(RESULT)
        assert wait_until(lambda: queue.qsize() == 1)  # the reconnected browser's answer reaches the run
    assert "s-overlap" not in active_connections  # the new connection's own close removes it


def test_a_reconnect_after_the_drop_reaches_the_same_queue():
    with client.websocket_connect("/ws") as first:
        assert register(first, "s-again")["type"] == "registered"
        queue = session_queues["s-again"]
    assert "s-again" not in active_connections and "s-again" not in session_types
    assert session_queues["s-again"] is queue  # kept while the browser reconnects
    with client.websocket_connect("/ws") as again:
        assert register(again, "s-again")["type"] == "registered"
        assert session_queues["s-again"] is queue
        again.send_json(RESULT)
        assert wait_until(lambda: queue.qsize() == 1)
