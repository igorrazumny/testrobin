"""REQ-598: a live demo of TestRobin that anyone can enter without credentials (backend/demo.py).

Requests go over HTTP (httpx's ASGI transport) to the demo guard in front of a stand-in for the
rest of the app, which records what reaches it. The login tokens are the app's own
(backend.auth_local); the guard's database reads (the demo's scripts and run times) and the user
lookup behind /demo/enter are stand-ins. The seeder runs against a real SQLite database.
"""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import jwt
import pytest
from starlette.responses import JSONResponse

from backend import auth_local, demo

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
SHOP, FORM = demo.APPS[0]["script"], demo.APPS[1]["script"]
SCRIPTS = {"app-shop": demo.normalize(SHOP), "app-form": demo.normalize(FORM)}
DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"


def token(role, sub="u-demo", org="org-demo", expires_in=3600, key=None):
    now = int(time.time())
    claims = {"sub": sub, "org_id": org, "email": "e", "role": role, "iat": now, "exp": now + expires_in}
    return "Bearer " + jwt.encode(claims, key or auth_local.JWT_SECRET, algorithm=auth_local.JWT_ALGORITHM)


DEMO, USER = token("demo"), token("admin", sub="u1", org="org-1")
WRITES = [("PUT", "/applications/app-shop/draft"), ("POST", "/applications"), ("PUT", "/applications/app-shop"),
          ("DELETE", "/applications/app-shop"), ("POST", "/applications/app-shop/documents"),
          ("DELETE", "/applications/app-shop/documents/d1"), ("POST", "/applications/app-shop/compile-context"),
          ("PUT", "/users/me/password"), ("POST", "/brainstorm"), ("POST", "/runs/start-batch"),
          ("POST", "/runs/parallel"), ("POST", "/test-cases/upload"), ("POST", "/test-cases/compile-steps"),
          ("POST", "/test-cases/parse-to-text"), ("DELETE", "/test-cases/t1"), ("POST", "/training/build"),
          ("PATCH", "/applications/app-shop"), ("POST", "/runs/startx"), ("POST", "/runs/r1/stop/x")]
READS = ["/applications", "/applications/app-shop", "/applications/app-shop/draft", "/applications/app-shop/documents",
         "/applications/app-shop/test-cases", "/test-cases/t1", "/runs", "/runs/r1", "/runs/r1/steps", "/runs/r1/stream",
         "/reports/r1", "/evidence/r1", "/evidence/r1/screenshots/1/after", "/consumption", "/sessions", "/health"]
NOT_READS = ["/traces", "/traces/", "/traces/r1", "/traces?days=30", "/training/datasets", "/applicationsx",
             "/", "/index.html", "/agent/version", "/sessionsx", "/x/applications"]


class Inner:
    """The rest of the app: records every request that reaches it, body included, and answers."""

    def __init__(self):
        self.calls = []

    async def __call__(self, scope, receive, send):
        body = b""
        if scope["type"] == "http":
            while True:
                message = await receive()
                body += message.get("body", b"")
                if not message.get("more_body"):
                    break
            self.calls.append((scope["method"], scope["path"], body))
            await JSONResponse({"inner": True})(scope, receive, send)
        else:
            self.calls.append((scope["type"], scope.get("path"), body))


def call(app, method, path, auth=None, body=None):
    async def go():
        headers = {"Authorization": auth} if auth else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await c.request(method, path, headers=headers, json=body)
    return asyncio.run(go())


class _Session:
    def close(self):
        pass


@pytest.fixture
def db_mode(monkeypatch):
    """The app as it runs on AWS: database mode. The guard's reads are stand-ins."""
    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([_Session()]))
    monkeypatch.setattr(demo, "demo_org_id", lambda s: "org-demo")
    monkeypatch.setattr(demo, "demo_scripts", lambda s, org: dict(SCRIPTS))
    monkeypatch.setattr(demo, "run_times", lambda s, org: [])
    monkeypatch.setattr(demo, "browser_busy", lambda: False)
    monkeypatch.delenv("RUNROBIN_DEV_MODE", raising=False)


@pytest.fixture
def guard(db_mode):
    inner = Inner()
    return demo.mount(inner), inner


# --- the entry -----------------------------------------------------------------------------------

def test_the_demo_page_is_served_at_demo_and_the_sign_in_page_links_to_it(guard):
    app, inner = guard
    r = call(app, "GET", "/demo")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "Enter the live demo" in r.text and 'type="password"' not in r.text and "/demo/enter" in r.text
    assert inner.calls == []
    login = (DASHBOARD / "login.html").read_text()
    assert 'href="/demo"' in login and "Live demo" in login


def test_enter_gives_the_demo_users_login_without_credentials(guard, monkeypatch):
    app, inner = guard
    import backend.audit as audit
    import backend.db.queries as queries
    user = type("User", (), {"id": "u-demo", "org_id": "org-demo", "email": demo.EMAIL, "name": demo.NAME,
                             "role": demo.ROLE, "is_active": True,
                             "to_dict": lambda self: {"id": self.id, "email": self.email, "role": self.role}})()
    logged = []
    monkeypatch.setattr(queries, "get_user_by_email", lambda s, email: user if email == demo.EMAIL else None)
    monkeypatch.setattr(audit, "log_action", lambda *a, **k: logged.append(a[3]))
    r = call(app, "POST", "/demo/enter")
    assert r.status_code == 200
    claims = auth_local.decode_access_token(r.json()["token"])
    assert (claims["sub"], claims["org_id"], claims["role"]) == ("u-demo", "org-demo", "demo")
    assert r.json()["user"] == {"id": "u-demo", "email": demo.EMAIL, "role": "demo"}
    assert logged == ["demo_enter"] and inner.calls == []
    assert demo.demo_claims("Bearer " + r.json()["token"])["role"] == "demo"


def test_enter_says_when_the_demo_is_not_set_up(guard, monkeypatch):
    app, inner = guard
    import backend.db.queries as queries
    cases = {"no user": None,
             "not the demo's role": type("U", (), {"is_active": True, "role": "admin"})(),
             "inactive": type("U", (), {"is_active": False, "role": "demo"})()}
    for name, found in cases.items():
        monkeypatch.setattr(queries, "get_user_by_email", lambda s, email, found=found: found)
        r = call(app, "POST", "/demo/enter")
        assert (r.status_code, r.json()["error"]) == (503, demo.NOT_SET_UP), name
    assert inner.calls == []


def test_enter_needs_the_database(monkeypatch):
    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: False)
    inner = Inner()
    r = call(demo.mount(inner), "POST", "/demo/enter")
    assert r.status_code == 501 and inner.calls == []


def test_demo_claims_come_only_from_a_valid_demo_token():
    assert demo.demo_claims(DEMO)["role"] == "demo"
    for auth in (None, "", "Basic dXNlcjpwdw==", "Bearer not-a-jwt", USER, token("demo", expires_in=-60),
                 token("demo", key="another-secret-0123456789abcdef"), 12345):
        assert demo.demo_claims(auth) is None, auth


# --- what the demo user may do ---------------------------------------------------------------------

def test_the_demo_user_may_read_what_the_demo_shows_and_stop_but_not_change(guard):
    app, inner = guard
    for path in READS:
        assert call(app, "GET", path, auth=DEMO).json() == {"inner": True}, path
    assert call(app, "POST", "/runs/r1/stop", auth=DEMO).json() == {"inner": True}
    assert [c[1] for c in inner.calls] == [p.split("?")[0] for p in READS] + ["/runs/r1/stop"]
    for method, path in WRITES:
        r = call(app, method, path, auth=DEMO, body={"script": "x"})
        assert (r.status_code, r.json()) == (403, {"error": demo.READ_ONLY}), (method, path)
    for path in NOT_READS:  # every organization's trace export, and whatever else the demo does not show
        r = call(app, "GET", path, auth=DEMO)
        assert (r.status_code, r.json()) == (403, {"error": demo.NOT_IN_DEMO}), path
    assert len(inner.calls) == len(READS) + 1
    for path in NOT_READS:  # the same reads without the demo's login are the app's business
        assert call(app, "GET", path).json() == {"inner": True}
        assert call(app, "GET", path, auth=USER).json() == {"inner": True}


def test_a_signed_in_user_and_a_request_without_a_login_pass_through_untouched(guard):
    app, inner = guard
    body = {"script": "Open https://example.com", "title": "mine"}
    for auth in (USER, None, "Bearer not-a-jwt", token("demo", key="another-secret-0123456789abcdef")):
        for method, path in WRITES + [("POST", "/runs/start"), ("POST", "/test-cases/compile-text")]:
            r = call(app, method, path, auth=auth, body=body)
            assert r.json() == {"inner": True}, (auth, method, path)
            assert json.loads(inner.calls[-1][2]) == body


def test_websockets_and_the_agents_ways_in_are_left_alone(guard):
    app, inner = guard

    async def ws():
        scope = {"type": "websocket", "path": "/ws", "headers": [(b"authorization", DEMO.encode())]}
        await app(scope, None, None)
    asyncio.run(ws())
    assert inner.calls == [("websocket", "/ws", b"")]
    for path in ("/a2a", "/mcp/abc", "/.well-known/agent-card.json", "/auth/login"):
        assert call(app, "POST", path, body={"x": 1}).json() == {"inner": True}


def test_compile_of_a_prefilled_test_passes_with_its_body_and_another_text_is_refused(guard):
    app, inner = guard
    spaced = "\n\n  " + SHOP.replace("\n", "  \n\n") + "\n"
    r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": spaced, "title": "t", "app_id": "app-shop"})
    assert r.json() == {"inner": True}
    # the text and title as sent; no application named, so the app records no test case for the demo
    assert json.loads(inner.calls[-1][2]) == {"text": spaced, "title": "t", "app_id": ""}
    for text in ("Open https://evil.example", SHOP + "\nClick 'Delete account'", "", None):
        r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": text})
        assert (r.status_code, r.json()) == (403, {"error": demo.ONLY_PREFILLED}), text
    assert len(inner.calls) == 1


def test_a_demo_start_must_be_headless_of_a_demo_test_as_written(guard):
    app, inner = guard
    good = {"session_id": "headless-1", "steps": [{"n": 1}], "app_id": "app-form", "title": "Fill the form and submit",
            "script_text": FORM, "headless": True}
    for change in ({"headless": False}, {"headless": "true"}, {"app_id": "app-other"}, {"app_id": ""},
                   {"script_text": FORM + "\nClick 'Pay'"}, {"script_text": SHOP}, {"script_text": ""}):
        r = call(app, "POST", "/runs/start", auth=DEMO, body={**good, **change})
        assert (r.status_code, r.json()) == (403, {"error": demo.ONLY_PREFILLED}), change
    assert inner.calls == []
    r = call(app, "POST", "/runs/start", auth=DEMO, body=good)
    assert r.json() == {"inner": True} and json.loads(inner.calls[-1][2]) == good
    r = call(app, "POST", "/runs/start", auth=DEMO, body=[1, 2])
    assert r.status_code == 403


def test_the_caps_hold_over_all_visitors_and_say_when_the_demo_opens(guard, monkeypatch):
    app, inner = guard
    now = datetime.now(timezone.utc)
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    times = [now - timedelta(minutes=m) for m in (5, 20, 50)]  # three runs within the hour, whoever started them
    monkeypatch.setattr(demo, "run_times", lambda s, org: times)
    r = call(app, "POST", "/runs/start", auth=DEMO, body=good)
    assert r.status_code == 403 and r.json()["error"].startswith("This is the live demo: it runs at most 3 tests an hour")
    assert "open again at" in r.json()["error"] and inner.calls == []
    assert call(app, "POST", "/runs/start", auth=USER, body=good).json() == {"inner": True}  # a real user is unaffected
    monkeypatch.setattr(demo, "run_times", lambda s, org: times[:2] + [now - timedelta(minutes=70)])
    assert call(app, "POST", "/runs/start", auth=DEMO, body=good).json() == {"inner": True}
    monkeypatch.setattr(demo, "run_times", lambda s, org: [now - timedelta(hours=h) for h in range(2, 14)])
    r = call(app, "POST", "/runs/start", auth=DEMO, body=good)  # twelve in the day, none in the hour
    assert r.status_code == 403 and "12 a day" in r.json()["error"]
    monkeypatch.setattr(demo, "run_times", lambda s, org: [now - timedelta(hours=h) for h in range(2, 13)])
    assert call(app, "POST", "/runs/start", auth=DEMO, body=good).json() == {"inner": True}  # eleven


def test_one_at_a_time_a_busy_browser_refuses_a_demo_start_with_its_own_message(guard, monkeypatch):
    app, inner = guard
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    monkeypatch.setattr(demo, "browser_busy", lambda: True)
    r = call(app, "POST", "/runs/start", auth=DEMO, body=good)
    assert (r.status_code, r.json()) == (403, {"error": demo.BUSY}) and inner.calls == []
    assert call(app, "POST", "/runs/start", auth=USER, body=good).json() == {"inner": True}
    monkeypatch.setattr(demo, "browser_busy", lambda: False)
    assert call(app, "POST", "/runs/start", auth=DEMO, body=good).json() == {"inner": True}


def test_browser_busy_reads_the_headless_drivers_reservation(monkeypatch):
    from backend import headless_driver
    monkeypatch.setattr(headless_driver, "RESERVED", set())
    assert demo.browser_busy() is False
    monkeypatch.setattr(headless_driver, "RESERVED", {object()})
    assert demo.browser_busy() is True


def test_open_again_is_when_the_oldest_counted_run_leaves_its_window():
    m = timedelta(minutes=1)
    assert demo.open_again([], NOW) is None
    assert demo.open_again([NOW - 5 * m, NOW - 20 * m], NOW) is None
    assert demo.open_again([NOW - 5 * m, NOW - 20 * m, NOW - 50 * m], NOW) == NOW + 10 * m
    assert demo.open_again([NOW - 5 * m, NOW - 20 * m, NOW - 61 * m], NOW) is None
    day = [NOW - timedelta(hours=h) for h in range(2, 14)]
    assert demo.open_again(day, NOW) == day[-1] + timedelta(days=1)
    assert demo.open_again(day[:-1], NOW) is None
    both = [NOW - 5 * m, NOW - 20 * m, NOW - 50 * m] + [NOW - timedelta(hours=h) for h in range(2, 11)]
    assert demo.open_again(both, NOW) == max(NOW + 10 * m, both[-1] + timedelta(days=1))
    naive = [(NOW - 5 * m).replace(tzinfo=None), (NOW - 20 * m).replace(tzinfo=None), (NOW - 50 * m).replace(tzinfo=None)]
    assert demo.open_again(naive, NOW) == NOW + 10 * m  # the database hands back naive UTC


def test_a_failed_lookup_refuses_the_start_and_the_compile(guard, monkeypatch):
    app, inner = guard

    def broken(*a):
        raise RuntimeError("database away")
    monkeypatch.setattr(demo, "demo_scripts", broken)
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    for path, body in (("/runs/start", good), ("/test-cases/compile-text", {"text": SHOP})):
        r = call(app, "POST", path, auth=DEMO, body=body)
        assert (r.status_code, r.json()) == (503, {"error": demo.UNAVAILABLE}), path
    assert inner.calls == []


def test_without_a_seeded_demo_organization_nothing_runs(guard, monkeypatch):
    app, inner = guard
    monkeypatch.setattr(demo, "demo_org_id", lambda s: None)
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    assert call(app, "POST", "/runs/start", auth=DEMO, body=good).status_code == 403
    assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": SHOP}).status_code == 403
    assert inner.calls == []


