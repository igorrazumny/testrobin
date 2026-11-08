"""REQ-612: each live demo visitor is a separate, temporary sandbox (backend.demo, backend.demo_visitors)."""
import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.responses import JSONResponse

from backend import auth_local, demo, demo_visitors as dv
from backend.evidence import active_evidence
from backend.folder_runs import RUNS
from backend.orchestrator import active_runs


@pytest.fixture(autouse=True)
def clean():
    dv.reset()
    yield
    dv.reset(); active_runs.clear(); active_evidence.clear(); RUNS.clear()


def login(visitor):
    return "Bearer " + auth_local.create_access_token("u", "org-demo", "e", "demo", extra={"visitor": visitor} if visitor else None)


class Inner:
    def __init__(self, answer=None):
        self.calls, self.answer = [], answer or {"inner": True}

    async def __call__(self, scope, receive, send):
        self.calls.append((scope["method"], scope["path"]))
        await JSONResponse(self.answer)(scope, receive, send)


def call(app, method, path, auth=None, cookie=None):
    async def go():
        headers = {}
        if auth:
            headers["Authorization"] = auth
        if cookie:
            headers["Cookie"] = dv.COOKIE + "=" + cookie
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await c.request(method, path, headers=headers)
    return asyncio.run(go())


@pytest.fixture
def two():
    a, b = dv.register(), dv.register()
    dv.add_run(a, "run-a"); dv.add_run(b, "run-b")
    inner = Inner()
    return demo.mount(inner), inner, a, b


@pytest.mark.parametrize("path", ["/runs/run-b", "/reports/run-b", "/evidence/run-b", "/evidence/run-b/screenshots/1/after", "/runs/run-b/stream"])
def test_a_visitor_never_reaches_another_visitors_run_with_a_login_or_a_cookie_or_nothing(two, path):
    app, inner, a, b = two
    assert call(app, "GET", path, auth=login(a)).status_code == 403
    assert call(app, "GET", path, cookie=a).status_code == 403
    assert call(app, "GET", path).status_code == 403
    assert inner.calls == []
    assert call(app, "GET", path, cookie=b).status_code == 200  # a picture carries only the cookie
    assert call(app, "GET", path, auth=login(b)).status_code == 200


def test_a_stop_and_a_real_users_login_do_not_reach_a_visitors_run(two):
    app, inner, a, b = two
    assert call(app, "POST", "/runs/run-b/stop", auth=login(a)).status_code == 403
    user = "Bearer " + auth_local.create_access_token("u1", "org-1", "e", "admin")
    assert call(app, "GET", "/reports/run-b", auth=user).status_code == 403
    assert call(app, "GET", "/reports/someone-elses", auth=user).status_code == 200 and inner.calls == [("GET", "/reports/someone-elses")]


def test_the_run_list_is_empty_and_activity_totals_are_closed(two):
    app, inner, a, _b = two
    assert call(app, "GET", "/runs", auth=login(a)).json() == {"runs": []}
    assert call(app, "GET", "/consumption", auth=login(a)).status_code == 403 and inner.calls == []


def test_a_suite_execution_belongs_to_its_visitor(two):
    a, b = dv.register(), dv.register()
    inner = Inner({"id": "job-a", "status": "pending"})
    app = demo.mount(inner)
    assert call(app, "POST", "/folders/f1/run", auth=login(a)).status_code == 200
    assert dv.owns_job(a, "job-a") and not dv.owns_job(b, "job-a")
    assert call(app, "GET", "/folder-runs/job-a", auth=login(b)).status_code == 403
    assert call(app, "POST", "/folder-runs/job-a/stop", auth=login(b)).status_code == 403
    assert call(app, "GET", "/folder-runs/job-a", auth=login(a)).status_code == 200


def test_a_login_without_a_live_visitor_is_sent_back_to_a_fresh_entry():
    app = demo.mount(Inner())
    for token in (login(None), login("gone")):
        r = call(app, "GET", "/applications", auth=token)
        assert r.status_code == 401 and "fresh start" in r.json()["error"]


def test_polling_is_not_activity_but_using_the_demo_is(two):
    app, _inner, a, _b = two
    dv.VISITORS[a]["last"] = 5
    for path in ("/sessions", "/health", "/runs/run-a"):
        call(app, "GET", path, auth=login(a))
    assert dv.VISITORS[a]["last"] == 5
    call(app, "GET", "/applications", auth=login(a))
    assert dv.VISITORS[a]["last"] > 5


def running(status="running"):
    return SimpleNamespace(status=status, abort_requested=False)


def test_an_idle_visitor_is_deleted_entirely_and_a_running_test_counts_as_activity():
    a = dv.register(now=0)
    dv.add_run(a, "r1"); dv.add_job(a, "j1")
    active_runs["r1"], active_evidence["r1"], RUNS["j1"] = running(), object(), {"status": "completed"}
    assert dv.sweep(now=dv.IDLE + 1) == [] and dv.known(a)  # still running
    active_runs["r1"].status = "completed"
    assert dv.sweep(now=dv.IDLE - 1) == [] and dv.known(a)  # not idle long enough
    assert dv.sweep(now=dv.IDLE + 1) == ["r1"]
    assert not dv.known(a) and dv.owner("r1") is None
    assert "r1" not in active_runs and "r1" not in active_evidence and "j1" not in RUNS


def test_sign_out_stops_what_runs_and_ends_the_sandbox(two):
    app, _inner, a, _b = two
    active_runs["run-a"] = running("completed")
    monkey = dv.scrub
    seen = []
    dv.scrub = seen.append
    try:
        assert call(app, "POST", "/demo/leave", auth=login(a)).json() == {"left": True}
    finally:
        dv.scrub = monkey
    assert not dv.known(a) and seen == [["run-a"]]
    assert call(app, "GET", "/applications", auth=login(a)).status_code == 401


def test_sign_out_of_a_running_test_asks_it_to_stop_and_keeps_it_until_stopped():
    a = dv.register()
    dv.add_run(a, "r1")
    active_runs["r1"] = running()
    assert dv.leave(a) == [] and active_runs["r1"].abort_requested and dv.known(a)
    active_runs["r1"].status = "aborted"
    assert dv.sweep() == ["r1"]


def test_stored_steps_are_removed_and_only_the_bare_rows_of_a_day_stay(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from backend import db
    from backend.db.models import Organization, Run, RunStep
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(tmp_path / "d.db"))
    monkeypatch.setenv("RUNROBIN_USE_DB", "true")
    db.reset_engine(); db.init_db()
    s = next(db.get_db())
    s.add(Organization(id="o", name="D", slug="d")); s.flush()
    old = datetime.now(timezone.utc) - timedelta(days=2)
    s.add_all([Run(id="new", org_id="o", status="completed", result_summary={"x": 1}), Run(id="old", org_id="o", created_at=old)]); s.flush()
    s.add_all([RunStep(run_id="new", step_order=1, action_type="click", result={"shot": "pixels"})]); s.commit()
    dv.purge_stored(s, "o")
    assert s.query(RunStep).count() == 0 and [r.id for r in s.query(Run).all()] == ["new"]
    assert s.query(Run).one().result_summary is None
    s.close(); db.reset_engine()


def test_entering_twice_makes_two_visitors_with_private_cookies(monkeypatch):
    user = SimpleNamespace(id="u", org_id="o", email="e", role="demo", is_active=True, to_dict=lambda: {"id": "u"})
    import backend.db, backend.db.queries, backend.audit
    monkeypatch.setattr(backend.db, "use_db", lambda: True)
    monkeypatch.setattr(backend.db, "get_db", lambda: iter([SimpleNamespace(close=lambda: None)]))
    monkeypatch.setattr(backend.db.queries, "get_user_by_email", lambda db, e: user)
    monkeypatch.setattr(backend.audit, "log_action", lambda *a, **k: None)
    first, second = demo.enter(), demo.enter()
    one, two = (auth_local.decode_access_token(json.loads(r.body)["token"])["visitor"] for r in (first, second))
    assert one != two and dv.known(one) and dv.known(two)
    cookie = first.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and one in cookie
