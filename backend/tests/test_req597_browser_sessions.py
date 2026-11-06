"""REQ-597 clause 1 (clarified 2026-11-06): every registration on TestRobin's browser channel (/ws) needs a
valid login, whatever kind of client it states; a session's name stays with the organization whose user
registered it first; every way to start a run on a session uses only the caller's organization's sessions;
the session list shows only one's own (backend/browser_sessions.py, backend/main.py).

The login check is the app's own (backend.auth_local.get_current_user) in database mode, as on AWS; only the
user lookup, and for the batch route the database session, are stand-ins.
"""
import logging
import time

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import auth_local, browser_sessions
from backend.main import active_connections, active_runs, app, session_types

client = TestClient(app)
USERS = {uid: type("User", (), {"id": uid, "org_id": org, "email": f"{uid}@example.com", "role": "admin",
                               "is_active": True})() for uid, org in (("ua", "org-a"), ("ub", "org-b"))}
# The run requests send no steps: a session check refuses them first, and code without the check answers
# "No steps to execute" instead, so a test fails at once and never starts a real run.
NO_STEPS = []


def login(uid, expires_in=3600):
    now = int(time.time())
    claims = {"sub": uid, "org_id": "ignored", "email": "e", "role": "admin", "iat": now, "exp": now + expires_in}
    return "Bearer " + jwt.encode(claims, auth_local.JWT_SECRET, algorithm=auth_local.JWT_ALGORITHM)


A, B = login("ua"), login("ub")
NOT_A_LOGIN = {"none": None, "basic": "Basic dXNlcjpwdw==", "malformed": "Bearer not-a-jwt",
               "expired": login("ua", expires_in=-60), "unknown user": login("nobody"), "not text": 12345}


class _Session:
    """A database session that finds nothing (the batch route's test-case lookup)."""

    def query(self, *a):
        return self

    def filter(self, *a):
        return self

    def all(self):
        return []

    def close(self):
        pass


@pytest.fixture
def db_mode(monkeypatch):
    """The app as it runs on AWS: database mode. Only the user lookup and the session are stand-ins."""
    import backend.db as db
    import backend.db.queries as queries

    def get_db():
        yield _Session()
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", get_db)
    monkeypatch.setattr(queries, "get_user_by_id", lambda session, uid: USERS.get(uid))
    monkeypatch.delenv("RUNROBIN_DEV_MODE", raising=False)


@pytest.fixture(autouse=True)
def fresh_owners():
    browser_sessions.owners.clear()
    yield
    browser_sessions.owners.clear()


def register(ws, name, auth=None, kind=None):
    msg = {"type": "register", "session_id": name}
    if auth is not None:
        msg["authorization"] = auth
    if kind:
        msg["agent_type"] = kind
    ws.send_json(msg)
    return ws.receive_json()


def assert_closed_for_policy(ws):
    with pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_json()
    assert closed.value.code == 1008


@pytest.mark.parametrize("auth", NOT_A_LOGIN.values(), ids=NOT_A_LOGIN.keys())
def test_a_registration_without_a_valid_login_is_closed_and_receives_nothing(db_mode, auth):
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-nologin", auth) == {"type": "error", "error": browser_sessions.REFUSED}
        assert "s-nologin" not in active_connections and "s-nologin" not in browser_sessions.owners
        assert_closed_for_policy(ws)


def test_the_local_agent_needs_the_login_too(db_mode):
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-local", kind="local")["type"] == "error"
        assert_closed_for_policy(ws)
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-local", A, kind="local") == {"type": "registered", "session_id": "s-local"}
        assert session_types["s-local"] == "local"


def test_a_valid_login_registers_and_its_organization_owns_the_name(db_mode):
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-1", A) == {"type": "registered", "session_id": "s-1"}
        assert "s-1" in active_connections and browser_sessions.owners["s-1"] == "org-a"
    assert "s-1" not in active_connections


def test_another_organization_cannot_take_a_connected_session(db_mode):
    with client.websocket_connect("/ws") as owner:
        assert register(owner, "s-x", A)["type"] == "registered"
        with client.websocket_connect("/ws") as other:
            assert register(other, "s-x", B)["type"] == "error"
            assert_closed_for_policy(other)
        # The owner's connection is left alone: a run's sends still find it, under its organization.
        assert "s-x" in active_connections and browser_sessions.owners["s-x"] == "org-a"


def test_the_name_stays_with_its_organization_after_a_disconnect(db_mode):
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-y", A)["type"] == "registered"
    with client.websocket_connect("/ws") as ws:  # another organization, while the owner is away
        assert register(ws, "s-y", B)["type"] == "error"
        assert_closed_for_policy(ws)
    with client.websocket_connect("/ws") as ws:  # the owner reconnects
        assert register(ws, "s-y", A) == {"type": "registered", "session_id": "s-y"}


def test_a_run_starts_only_on_a_session_of_the_callers_organization(db_mode):
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-run", A)["type"] == "registered"
        before = len(active_runs)
        body = {"session_id": "s-run", "steps": NO_STEPS}
        assert client.post("/runs/start", json=body, headers={"Authorization": B}).json() == {
            "error": "No session connected: s-run"}
        assert client.post("/runs/start", json=body).status_code == 401
        r = client.post("/runs/start", json=body, headers={"Authorization": A})
        assert r.json() == {"error": "No steps to execute"}  # past the session check
        assert len(active_runs) == before


def test_a_batch_runs_only_on_a_session_of_the_callers_organization(db_mode):
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-batch", A)["type"] == "registered"
        body = {"session_id": "s-batch", "test_case_ids": ["tc-1"]}
        assert client.post("/runs/start-batch", json=body, headers={"Authorization": B}).json() == {
            "error": "No session connected: s-batch"}
        r = client.post("/runs/start-batch", json=body, headers={"Authorization": A})
        assert r.status_code == 404 and r.json() == {"error": "No test cases found"}  # past the session check


def test_a_parallel_run_needs_a_login_and_only_the_callers_sessions(db_mode):
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-par", A)["type"] == "registered"
        body = {"session_ids": ["s-par"], "steps": NO_STEPS}
        assert client.post("/runs/parallel", json=body).status_code == 401
        assert client.post("/runs/parallel", json=body, headers={"Authorization": B}).json() == {
            "error": "Sessions not connected: ['s-par']"}
        assert client.post("/runs/parallel", json=body, headers={"Authorization": A}).json() == {
            "error": "No steps to execute"}  # past the session check


def test_the_session_list_shows_only_the_callers_organization(db_mode):
    with client.websocket_connect("/ws") as wa, client.websocket_connect("/ws") as wb:
        assert register(wa, "s-la", A)["type"] == "registered"
        assert register(wb, "s-lb", B)["type"] == "registered"
        mine = lambda auth: [s["session_id"] for s in client.get("/sessions", headers={"Authorization": auth}).json()["sessions"]]
        assert mine(A) == ["s-la"] and mine(B) == ["s-lb"]


def test_a_refusal_never_writes_the_login_to_the_log(db_mode, caplog):
    signature = B.split(".")[-1]  # the login's signature: no log record may contain it
    with caplog.at_level(logging.DEBUG):
        with client.websocket_connect("/ws") as owner:
            assert register(owner, "s-log", A)["type"] == "registered"
            with client.websocket_connect("/ws") as other:
                assert register(other, "s-log", B)["type"] == "error"
                assert_closed_for_policy(other)
    assert any("REQ-597" in r.getMessage() for r in caplog.records)
    assert not any(signature in r.getMessage() for r in caplog.records)


def test_without_a_database_everything_works_as_today(monkeypatch):
    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: False)  # local development: every login is the dev user
    with client.websocket_connect("/ws") as ws:
        assert register(ws, "s-dev") == {"type": "registered", "session_id": "s-dev"}
        assert client.post("/runs/start", json={"session_id": "s-dev", "steps": NO_STEPS}).json() == {
            "error": "No steps to execute"}
        assert [s["session_id"] for s in client.get("/sessions").json()["sessions"]] == ["s-dev"]
