"""REQ-596: /traces, /traces/<run id> and /sessions need a valid login (backend/login_guard.py).

Requests go over HTTP (httpx's ASGI transport) to the guard in front of a stand-in for the
rest of the app. The login check is the app's own (backend.auth_local.get_current_user) in
database mode, as on AWS; only the user lookup is a stand-in. A refusal is compared with
what FastAPI itself answers when a route makes the same check.
"""
import asyncio
import threading
import time
from pathlib import Path

import httpx
import jwt
import pytest
from fastapi import FastAPI, Header
from starlette.responses import JSONResponse

from backend import auth_local, login_guard

GUARDED = ["/traces", "/traces/", "/traces?days=30", "/traces/run-1", "/traces/run-1/",
           "/sessions", "/sessions/", "/sessions?x=1"]
OPEN = ["/health", "/", "/runs", "/runs/run-1", "/reports/run-1", "/evidence/run-1", "/auth/login",
        "/mcp/abc", "/a2a", "/.well-known/agent-card.json", "/architecture/", "/static/app.js",
        "/tracesx", "/sessionsx", "/trace", "/session", "/api/traces", "/x/sessions"]
USER = type("User", (), {"id": "u1", "org_id": "org-1", "email": "igor@example.com",
                         "role": "admin", "is_active": True})()


def token(sub="u1", expires_in=3600, key=None):
    now = int(time.time())
    claims = {"sub": sub, "org_id": "org-1", "email": "e", "role": "admin", "iat": now, "exp": now + expires_in}
    return jwt.encode(claims, key or auth_local.JWT_SECRET, algorithm=auth_local.JWT_ALGORITHM)


BAD = {  # Authorization header -> the detail the app's check answers with
    "no login": (None, "Missing authorization token"),
    "not a bearer": ("Basic dXNlcjpwdw==", "Missing authorization token"),
    "malformed": ("Bearer not-a-jwt", "Invalid token: "),
    "expired": (f"Bearer {token(expires_in=-60)}", "Token expired"),
    "other key": (f"Bearer {token(key='another-secret-0123456789abcdef')}", "Invalid token: "),
    "unknown user": (f"Bearer {token(sub='nobody')}", "User not found"),
}


class Inner:
    """Stands in for the rest of the app: records what reaches it."""

    def __init__(self):
        self.seen = []

    async def __call__(self, scope, receive, send):
        self.seen.append((scope["path"], scope.get("query_string", b"").decode()))
        await JSONResponse({"inner": scope["path"]})(scope, receive, send)


@pytest.fixture
def db_mode(monkeypatch):
    """The app as it runs on AWS: database mode. Only the user lookup is a stand-in."""
    import backend.db as db
    import backend.db.queries as queries

    def get_db():
        yield type("Session", (), {"close": lambda self: None})()
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", get_db)
    monkeypatch.setattr(queries, "get_user_by_id", lambda session, uid: USER if uid == "u1" else None)
    monkeypatch.delenv("RUNROBIN_DEV_MODE", raising=False)


def get(app, path, headers=()):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="https://app.testrobin.ai") as client:
            return await client.get(path, headers=list(headers))
    return asyncio.run(go())


def auth(value):
    return [] if value is None else [("Authorization", value)]


@pytest.mark.parametrize("path", GUARDED)
@pytest.mark.parametrize("kind", list(BAD))
def test_without_a_valid_login_the_routes_answer_401_and_reach_nothing(db_mode, path, kind):
    header, detail = BAD[kind]
    inner = Inner()
    r = get(login_guard.mount(inner), path, auth(header))
    assert r.status_code == 401 and set(r.json()) == {"detail"} and r.json()["detail"].startswith(detail)
    assert inner.seen == []


@pytest.mark.parametrize("path", GUARDED)
def test_with_a_valid_login_the_routes_answer_as_today(db_mode, path):
    inner = Inner()
    r = get(login_guard.mount(inner), path, auth(f"Bearer {token()}"))
    want_path, _, want_query = path.partition("?")
    assert r.status_code == 200 and inner.seen == [(want_path, want_query)]


@pytest.mark.parametrize("path", OPEN)
def test_every_other_path_passes_through_unchanged_without_a_login(db_mode, path):
    inner = Inner()
    r = get(login_guard.mount(inner), path)
    assert r.status_code == 200 and inner.seen == [(path.partition("?")[0], "")]


@pytest.mark.parametrize("headers", [*(auth(h) for h, _ in BAD.values()),
                                     [("Authorization", f"Bearer {token()}"), ("Authorization", "Basic x")],
                                     [("Authorization", "Basic x"), ("Authorization", f"Bearer {token()}")]])
def test_a_refusal_is_the_apps_usual_answer(db_mode, headers):
    probe = FastAPI()

    @probe.get("/probe")
    def probe_route(authorization: str = Header(None)):  # how the protected routes check a login
        auth_local.get_current_user(authorization)
        return {"inner": "/probe"}
    usual, guarded = get(probe, "/probe", headers), get(login_guard.mount(Inner()), "/sessions", headers)
    assert (guarded.status_code, guarded.json() if guarded.status_code == 401 else None) == \
           (usual.status_code, usual.json() if usual.status_code == 401 else None)
    assert guarded.headers["content-type"] == usual.headers["content-type"]


def test_without_a_database_everyone_gets_in_as_today(monkeypatch):
    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: False)
    inner = Inner()
    for path in GUARDED:
        assert get(login_guard.mount(inner), path).status_code == 200
    assert len(inner.seen) == len(GUARDED)


def test_lifespan_and_websocket_events_pass_through_unchecked():
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["type"])

    def never(authorization):
        raise AssertionError("checked a non-HTTP event")
    app = login_guard.mount(inner, check=never)
    asyncio.run(app({"type": "lifespan"}, None, None))
    asyncio.run(app({"type": "websocket", "path": "/sessions"}, None, None))
    assert calls == ["lifespan", "websocket"]


def test_the_check_runs_off_the_event_loop():
    # get_current_user reads the user from the database, so it must not block the loop.
    threads = []
    app = login_guard.mount(Inner(), check=lambda authorization: threads.append(threading.current_thread()))
    assert get(app, "/traces").status_code == 200
    assert threads and threads[0] is not threading.main_thread()


def test_the_app_mounts_the_guard_outermost():
    # Outside every way in (MCP, A2A, the demo); REQ-594's controller paths, its record of use and its
    # origin check (who may reach the app at all) wrap it in turn.
    lines = [line.strip() for line in (Path(__file__).resolve().parents[1] / "asgi.py").read_text(
        encoding="utf-8").splitlines() if line.strip().startswith("app = ")]
    assert lines[-4:] == ["app = login_guard.mount(app)", "app = control.mount(app)",
                          "app = activity.mount(app)", "app = origin_guard.mount(app)"]
    assert lines.index("app = login_guard.mount(app)") > lines.index("app = demo.mount(app)")
