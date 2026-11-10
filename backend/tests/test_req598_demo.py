"""REQ-598: a live demo of TestRobin that anyone can enter without credentials (backend/demo.py).

Requests go over HTTP (httpx's ASGI transport) to the demo guard in front of a stand-in for the
rest of the app, which records what reaches it; two cases put the guard in front of the real app
(backend.main) to prove the stop route sees what the guard lets through and the compile route is
never reached by the demo. The login tokens are the app's own (backend.auth_local); the guard's
database reads and writes (the demo's applications, run times, run owners, prepared steps), the
compiler and the user lookups are stand-ins. The seeder and the prepared-steps storage are tested
in test_req598_demo_seed.py against a real SQLite database.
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

from backend import auth_local, demo, demo_visitors
from backend.main import app as MAIN_APP  # imported before any fixture turns database mode on

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
VISITOR = "visitor-under-test"


@pytest.fixture(autouse=True)
def the_visitor():
    """REQ-612: the requests below come from one registered visitor, who owns run-demo."""
    demo_visitors.reset()
    demo_visitors.VISITORS[VISITOR] = demo_visitors._entry(time.time())
    demo_visitors.add_run(VISITOR, "run-demo")
    yield
    demo_visitors.reset()
SHOP, FORM = demo.APPS[0]["script"], demo.APPS[1]["script"]
SHOP_TITLE, FORM_TITLE = demo.APPS[0]["title"], demo.APPS[1]["title"]
PREPARED_SHOP = [{"step_number": i, "action_type": "click", "target": f"shop {i}"} for i in range(1, 14)]
PREPARED_FORM = [{"step_number": i, "action_type": "click", "target": f"form {i}"} for i in range(1, 9)]
RUN_ORGS = {"run-demo": "org-demo", "run-other": "org-other"}   # what the runs table says
DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"


def token(role, sub="u-demo", org="org-demo", expires_in=3600, key=None):
    now = int(time.time())
    claims = {"sub": sub, "org_id": org, "email": "e", "role": role, "iat": now, "exp": now + expires_in, "visitor": VISITOR}
    return "Bearer " + jwt.encode(claims, key or auth_local.JWT_SECRET, algorithm=auth_local.JWT_ALGORITHM)


DEMO, USER = token("demo"), token("admin", sub="u1", org="org-1")
WRITES = [("PUT", "/applications/app-shop/draft"), ("POST", "/applications"), ("PUT", "/applications/app-shop"),
          ("DELETE", "/applications/app-shop"), ("POST", "/applications/app-shop/documents"),
          ("DELETE", "/applications/app-shop/documents/d1"), ("POST", "/applications/app-shop/compile-context"),
          ("PUT", "/users/me/password"), ("POST", "/brainstorm"), ("POST", "/runs/start-batch"),
          ("POST", "/runs/parallel"), ("POST", "/test-cases/upload"), ("POST", "/test-cases/compile-steps"),
          ("POST", "/test-cases/parse-to-text"), ("DELETE", "/test-cases/t1"), ("POST", "/training/build"),
          ("PATCH", "/applications/app-shop"), ("POST", "/runs/startx"), ("POST", "/runs/run-demo/stop/x"),
          ("DELETE", "/runs/run-demo"), ("PUT", "/reports/run-demo")]
READS = ["/applications", "/applications/app-shop", "/applications/app-shop/draft", "/applications/app-shop/documents",
         "/applications/app-shop/test-cases", "/test-cases/t1", "/runs/run-demo", "/runs/run-demo/steps",
         "/runs/run-demo/stream", "/reports/run-demo", "/evidence/run-demo", "/evidence/run-demo/screenshots/1/after",
         "/sessions", "/health"]
NOT_READS = ["/consumption", "/traces", "/traces/", "/traces/run-demo", "/traces?days=30", "/training/datasets", "/applicationsx",
             "/", "/index.html", "/agent/version", "/sessionsx", "/x/applications"]
OTHERS_RUNS = ["/runs/run-other", "/runs/run-other/steps", "/runs/run-other/stream", "/reports/run-other",
               "/evidence/run-other", "/evidence/run-other/screenshots/1/after", "/runs/nobody", "/reports/nobody"]
GOOD_START = {"session_id": "headless-1", "steps": [{"n": 1}], "app_id": "app-form", "title": FORM_TITLE,
              "script_text": FORM, "headless": True}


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


def call_many(app, requests):
    """Several requests at once (one event loop), as several visitors would send them."""
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await asyncio.gather(*(c.request(m, p, headers={"Authorization": a} if a else {}, json=b)
                                          for m, p, a, b in requests))
    return asyncio.run(go())


class _Session:
    def close(self):
        pass


class Demo:
    """The demo's rows and compiler as stand-ins: applications with their prepared steps, run times, run
    owners, the compiler's calls and the stored preparations."""

    def __init__(self):
        self.apps = {"app-shop": {"script": SHOP, "title": SHOP_TITLE, "prepared": PREPARED_SHOP},
                     "app-form": {"script": FORM, "title": FORM_TITLE, "prepared": PREPARED_FORM}}
        self.times, self.compiled, self.stored, self.busy = [], [], [], False
        self.compile_fails, self.store_fails, self.compile_takes = False, False, 0.0

    def lookup(self, db, org):
        return {k: dict(v) for k, v in self.apps.items()}

    def compile(self, script):
        self.compiled.append(script)
        if self.compile_takes:
            time.sleep(self.compile_takes)
        if self.compile_fails:
            raise RuntimeError("the model is away")
        return [{"step_number": i, "action_type": "compiled", "target": line}
                for i, line in enumerate(demo.normalize(script).splitlines(), 1)]

    def store(self, db, app_id, script, steps):
        if self.store_fails:
            raise RuntimeError("database away")
        self.stored.append(app_id)
        self.apps[app_id]["prepared"] = steps


@pytest.fixture
def stand_in(monkeypatch):
    """The app as it runs on AWS: database mode. The guard's reads, writes and compiler are stand-ins."""
    import backend.db as db
    d = Demo()
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([_Session()]))
    monkeypatch.setattr(demo, "demo_org_id", lambda s: "org-demo")
    monkeypatch.setattr(demo, "demo_apps", d.lookup)
    monkeypatch.setattr(demo, "run_times", lambda s, org: list(d.times))
    monkeypatch.setattr(demo, "run_org", lambda s, rid: RUN_ORGS.get(rid))
    monkeypatch.setattr(demo, "browser_busy", lambda: d.busy)
    monkeypatch.setattr(demo, "compile_script", d.compile)
    monkeypatch.setattr(demo, "store_prepared", d.store)
    monkeypatch.setattr(demo, "ATTEMPTS", [])
    monkeypatch.delenv("RUNROBIN_DEV_MODE", raising=False)
    return d


@pytest.fixture
def guard(stand_in):
    inner = Inner()
    return demo.mount(inner), inner


def _user(uid, org, role):
    return type("User", (), {"id": uid, "org_id": org, "email": f"{uid}@example.com", "name": uid, "role": role,
                             "is_active": True, "password_hash": None})()


@pytest.fixture
def real(stand_in, monkeypatch):
    """The guard in front of the real app, with the app's own login check resolving two users."""
    import backend.db.queries as queries
    users = {"u-demo": _user("u-demo", "org-demo", "demo"), "u1": _user("u1", "org-1", "admin")}
    monkeypatch.setattr(queries, "get_user_by_id", lambda s, uid: users.get(uid))
    return demo.mount(MAIN_APP)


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
        assert (r.status_code, r.json()["error"]) == (409, demo.NOT_SET_UP), name   # REQ-594 clause 6: never 503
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

def test_the_demo_user_may_read_what_the_demo_shows_and_stop_its_run_but_not_change(guard):
    app, inner = guard
    for path in READS:
        assert call(app, "GET", path, auth=DEMO).json() == {"inner": True}, path
    assert call(app, "POST", "/runs/run-demo/stop", auth=DEMO).json() == {"inner": True}
    assert [c[1] for c in inner.calls] == [p.split("?")[0] for p in READS] + ["/runs/run-demo/stop"]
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


def test_runs_reports_and_evidence_are_the_demos_own_runs_only(guard, monkeypatch):
    app, inner = guard
    for path in OTHERS_RUNS:  # another organization's run, or one the database does not know
        r = call(app, "GET", path, auth=DEMO)
        assert (r.status_code, r.json()) == (403, {"error": demo.NOT_IN_DEMO}), path
    r = call(app, "POST", "/runs/run-other/stop", auth=DEMO)
    assert (r.status_code, r.json()) == (403, {"error": demo.NOT_IN_DEMO})
    r = call(app, "POST", "/runs/nobody/stop", auth=DEMO)
    assert r.status_code == 403 and inner.calls == []
    for path in OTHERS_RUNS:  # a signed-in user is the app's business, with no lookup by the guard
        assert call(app, "GET", path, auth=USER).json() == {"inner": True}
    assert call(app, "POST", "/runs/run-other/stop", auth=USER).json() == {"inner": True}
    assert call(app, "POST", "/runs/run-other/stop").json() == {"inner": True}


def test_the_real_stop_route_stops_only_the_demos_own_run(real, monkeypatch):
    from backend.main import active_runs
    from backend.orchestrator import ExecutionRun
    mine = ExecutionRun(run_id="run-demo", session_id="h", steps=[{}], org_id="org-demo", title="mine")
    theirs = ExecutionRun(run_id="run-other", session_id="h", steps=[{}], org_id="org-other", title="theirs")
    monkeypatch.setitem(active_runs, "run-demo", mine)
    monkeypatch.setitem(active_runs, "run-other", theirs)
    r = call(real, "POST", "/runs/run-other/stop", auth=DEMO)
    assert (r.status_code, r.json()) == (403, {"error": demo.NOT_IN_DEMO})
    assert theirs.abort_requested is False
    r = call(real, "GET", "/runs/run-other/steps", auth=DEMO)
    assert r.status_code == 403 and r.json() == {"error": demo.NOT_IN_DEMO}
    r = call(real, "POST", "/runs/run-demo/stop", auth=DEMO)
    assert (r.status_code, r.json()) == (200, {"run_id": "run-demo", "status": "stopping"})
    assert mine.abort_requested is True
    r = call(real, "POST", "/runs/run-other/stop", auth=USER)  # the app's own behavior for a signed-in user
    assert r.status_code == 200 and theirs.abort_requested is True


def test_a_signed_in_user_and_a_request_without_a_login_pass_through_untouched(guard):
    app, inner = guard
    demo_visitors.reset()  # run-demo is nobody's here; a visitor's own run is closed to others (test_req612_sandbox)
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


# --- preparing a test: the stored steps, never the visitor's text, never an unbounded model call ------

def test_a_prepared_test_is_served_from_its_stored_steps_whatever_the_visitor_sends(guard, stand_in):
    app, inner = guard
    variants = [SHOP, "\n\n  " + SHOP.replace("\n", "  \n\n") + "\n", SHOP + "\n\n", "  " + SHOP]
    for text in variants:
        r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": text, "title": "my title", "app_id": "app-shop"})
        assert (r.status_code, r.json()) == (200, {"title": SHOP_TITLE, "steps": PREPARED_SHOP}), text
    assert inner.calls == [] and stand_in.compiled == []  # the app's compile route and the model see nothing
    for text in ("Open https://evil.example", SHOP + "\nClick 'Delete account'", "", None):
        r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": text})
        assert (r.status_code, r.json()) == (403, {"error": demo.ONLY_PREFILLED}), text
    assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body=[1, 2]).status_code == 403
    assert inner.calls == [] and stand_in.compiled == []


def test_a_test_not_yet_prepared_is_compiled_once_for_everyone_and_kept(guard, stand_in):
    app, inner = guard
    stand_in.apps["app-form"]["prepared"] = None
    stand_in.compile_takes = 0.02  # long enough for the four visitors below to overlap
    answers = call_many(app, [("POST", "/test-cases/compile-text", DEMO, {"text": FORM})] * 4)
    steps = stand_in.compile(FORM)  # what the compiler answered; counted below as the fifth call
    assert [a.status_code for a in answers] == [200] * 4
    assert all(a.json() == {"title": FORM_TITLE, "steps": steps} for a in answers)
    assert stand_in.compiled == [FORM, FORM]  # one model call for the four visitors, plus this test's own
    assert stand_in.stored == ["app-form"] and stand_in.apps["app-form"]["prepared"] == steps
    assert inner.calls == []
    r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": "  " + FORM})
    assert r.json()["steps"] == steps and len(stand_in.compiled) == 2  # kept: no further model call
    r = call(app, "POST", "/runs/start", auth=DEMO, body={**GOOD_START, "steps": [{"n": "theirs"}]})
    assert r.json() == {"inner": True}  # the run uses the prepared steps, not the visitor's
    assert json.loads(inner.calls[-1][2]) == {**GOOD_START, "steps": steps}


def test_preparing_is_bounded_whatever_the_cache_or_the_model_does(guard, stand_in):
    app, inner = guard
    stand_in.apps["app-form"]["prepared"] = None
    stand_in.compile_fails = True  # the model, or the compiler's cache and its fallback, fail
    for _ in range(3):
        r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": FORM})
        assert (r.status_code, r.json()) == (500, {"error": demo.NOT_PREPARABLE}) and r.headers["retry-after"] == "60"
    r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": FORM})  # the fourth in the hour
    assert r.status_code == 429 and r.json()["error"].startswith("This is the live demo: its tests could not be prepared")
    assert 0 < int(r.headers["retry-after"]) <= 3600   # until the hour's first attempt is an hour old
    assert "Try again at" in r.json()["error"]
    assert len(stand_in.compiled) == 3  # three model calls an hour, whatever the visitors send
    stand_in.compile_fails = False
    assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": FORM}).status_code == 429
    assert len(stand_in.compiled) == 3
    r = call(app, "POST", "/runs/start", auth=DEMO, body=GOOD_START)  # not prepared: no run
    assert (r.status_code, r.json()) == (403, {"error": demo.NOT_PREPARED}) and inner.calls == []
    # a store that fails keeps the answer and counts the next preparation against the same bound
    stand_in.compiled.clear()
    demo.ATTEMPTS.clear()
    stand_in.store_fails = True
    r = call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": FORM})
    assert r.status_code == 200 and len(r.json()["steps"]) == 8 and stand_in.stored == []
    assert stand_in.apps["app-form"]["prepared"] is None
    for _ in range(2):
        assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": FORM}).status_code == 200
    assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": FORM}).status_code == 429
    assert len(stand_in.compiled) == 3
    assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": SHOP}).status_code == 200  # the prepared test still serves
    assert len(stand_in.compiled) == 3 and inner.calls == []


def test_the_real_compile_route_is_never_reached_by_the_demo(real, stand_in, monkeypatch):
    import backend.main as m

    def never(parsed):
        raise AssertionError("the demo's compile reached the app's compiler")
    monkeypatch.setattr(m, "compile_steps", never)
    stand_in.apps["app-shop"]["prepared"] = None
    answers = call_many(real, [("POST", "/test-cases/compile-text", DEMO,
                                {"text": t, "title": "x", "app_id": "app-shop"})
                               for t in (SHOP, "\n\n  " + SHOP.replace("\n", "  \n\n") + "\n", SHOP + "\n\n", "  " + SHOP)])
    assert [a.status_code for a in answers] == [200] * 4
    assert all(a.json()["title"] == SHOP_TITLE and len(a.json()["steps"]) == 13 for a in answers)
    assert all("test_case_id" not in a.json() for a in answers)  # no test case was recorded
    assert stand_in.compiled == [SHOP] and stand_in.stored == ["app-shop"]  # one model call, kept
    with pytest.raises(AssertionError, match="reached the app's compiler"):  # a signed-in user: the app's own route
        call(real, "POST", "/test-cases/compile-text", auth=USER, body={"text": SHOP})


def test_a_demo_start_must_be_headless_of_a_demo_test_as_written(guard, stand_in):
    app, inner = guard
    for change in ({"headless": False}, {"headless": "true"}, {"app_id": "app-other"}, {"app_id": ""},
                   {"app_id": "app-shop"}, {"script_text": FORM + "\nClick 'Pay'"}, {"script_text": SHOP},
                   {"script_text": ""}):
        r = call(app, "POST", "/runs/start", auth=DEMO, body={**GOOD_START, **change})
        assert (r.status_code, r.json()) == (403, {"error": demo.ONLY_PREFILLED}), change
    assert inner.calls == []
    r = call(app, "POST", "/runs/start", auth=DEMO, body=GOOD_START)
    assert r.json() == {"inner": True} and json.loads(inner.calls[-1][2]) == {**GOOD_START, "steps": PREPARED_FORM}
    spaced = {**GOOD_START, "script_text": "\n " + FORM.replace("\n", " \n\n"), "title": "a title of the visitor's"}
    r = call(app, "POST", "/runs/start", auth=DEMO, body=spaced)  # the run is the stored test, as stored
    assert r.json() == {"inner": True} and json.loads(inner.calls[-1][2]) == {**GOOD_START, "steps": PREPARED_FORM}
    r = call(app, "POST", "/runs/start", auth=DEMO, body=[1, 2])
    assert r.status_code == 403


def test_a_start_the_guard_lets_through_is_the_matched_test_with_its_id_and_nothing_of_the_visitors(guard, stand_in):
    """F-BG-1: a start whose body omitted app_id passed the guard and
    was forwarded without one; backend.main.start_run writes the Run row only when app_id is set, so such a run
    was neither counted by the caps (run_times) nor owned (run_org). The guard now builds the forwarded body
    from the matched test: the visitor's fields, app_id included, never reach the app."""
    app, inner = guard
    canonical = {**GOOD_START, "steps": PREPARED_FORM}
    without_id = {k: v for k, v in GOOD_START.items() if k != "app_id"}
    r = call(app, "POST", "/runs/start", auth=DEMO, body=without_id)
    assert r.json() == {"inner": True} and json.loads(inner.calls[-1][2]) == canonical
    visitors = {**without_id, "test_case_id": "t-of-another-org", "app_url": "https://elsewhere.example",
                "source_file": "x", "title": "the visitor's", "steps": [{"n": 9}], "extra": {"a": 1}}
    r = call(app, "POST", "/runs/start", auth=DEMO, body=visitors)
    assert r.json() == {"inner": True} and json.loads(inner.calls[-1][2]) == canonical
    before = len(inner.calls)
    for body in ({**without_id, "script_text": FORM + "\nClick 'Pay'"}, {**without_id, "script_text": ""},
                 {**GOOD_START, "app_id": 123}, {**GOOD_START, "app_id": ["app-form"]}):
        r = call(app, "POST", "/runs/start", auth=DEMO, body=body)
        assert (r.status_code, r.json()) == (403, {"error": demo.ONLY_PREFILLED}), body
    assert len(inner.calls) == before


def test_the_caps_hold_over_all_visitors_and_say_when_the_demo_opens(guard, stand_in):
    app, inner = guard
    now = datetime.now(timezone.utc)
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    compile_ = {"text": SHOP, "title": "t", "app_id": "app-shop"}
    stand_in.times = [now - timedelta(minutes=m) for m in (5, 20, 50)]  # three runs within the hour, whoever started them
    for path, body in (("/runs/start", good), ("/test-cases/compile-text", compile_)):  # preparing counts as well
        r = call(app, "POST", path, auth=DEMO, body=body)
        assert r.status_code == 403 and r.json()["error"].startswith("This is the live demo: it runs at most 3 tests an hour")
        assert "open again at" in r.json()["error"] and inner.calls == []
    assert call(app, "POST", "/runs/start", auth=USER, body=good).json() == {"inner": True}  # a real user is unaffected
    stand_in.times = stand_in.times[:2] + [now - timedelta(minutes=70)]
    assert call(app, "POST", "/runs/start", auth=DEMO, body=good).json() == {"inner": True}
    assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body=compile_).status_code == 200
    stand_in.times = [now - timedelta(hours=h) for h in range(2, 14)]
    r = call(app, "POST", "/runs/start", auth=DEMO, body=good)  # twelve in the day, none in the hour
    assert r.status_code == 403 and "12 a day" in r.json()["error"]
    stand_in.times = [now - timedelta(hours=h) for h in range(2, 13)]
    assert call(app, "POST", "/runs/start", auth=DEMO, body=good).json() == {"inner": True}  # eleven


def test_one_at_a_time_a_busy_browser_refuses_a_demo_start_with_its_own_message(guard, stand_in):
    app, inner = guard
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    stand_in.busy = True
    r = call(app, "POST", "/runs/start", auth=DEMO, body=good)
    assert (r.status_code, r.json()) == (403, {"error": demo.BUSY, "busy": True}) and inner.calls == []
    assert call(app, "POST", "/runs/start", auth=USER, body=good).json() == {"inner": True}
    stand_in.busy = False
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


def test_parsed_steps_are_the_compile_routes_parsing():
    script = "1. Open https://example.com\n\n  2) Click 'Go'  \nCheck that the page says 'Done'\n"
    assert demo.parsed_steps(script) == [{"step_number": 1, "description": "Open https://example.com"},
                                         {"step_number": 2, "description": "Click 'Go'"},
                                         {"step_number": 3, "description": "Check that the page says 'Done'"}]
    assert demo.script_hash(script) == demo.script_hash("1. Open https://example.com\n2) Click 'Go'\nCheck that the page says 'Done'")
    assert demo.script_hash(SHOP) != demo.script_hash(FORM)


def test_a_failed_lookup_refuses_the_start_and_the_compile(guard, monkeypatch):
    app, inner = guard

    def broken(*a):
        raise RuntimeError("database away")
    monkeypatch.setattr(demo, "demo_apps", broken)
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    for path, body in (("/runs/start", good), ("/test-cases/compile-text", {"text": SHOP})):
        r = call(app, "POST", path, auth=DEMO, body=body)
        assert (r.status_code, r.json()) == (500, {"error": demo.UNAVAILABLE}), path
        assert r.headers["retry-after"] == "60", path
    assert inner.calls == []


def test_without_a_seeded_demo_organization_nothing_runs(guard, monkeypatch):
    app, inner = guard
    monkeypatch.setattr(demo, "demo_org_id", lambda s: None)
    good = {"session_id": "h", "steps": [{}], "app_id": "app-shop", "script_text": SHOP, "headless": True}
    assert call(app, "POST", "/runs/start", auth=DEMO, body=good).status_code == 403
    assert call(app, "POST", "/test-cases/compile-text", auth=DEMO, body={"text": SHOP}).status_code == 403
    assert inner.calls == []
