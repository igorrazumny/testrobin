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


def call(app, method, path, auth=None, key=None):
    async def go():
        headers = {}
        if auth:
            headers["Authorization"] = auth
        path_ = path + ("?vk=" + key if key else "")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await c.request(method, path_, headers=headers)
    return asyncio.run(go())


@pytest.fixture
def two():
    a, b = dv.register(), dv.register()
    dv.add_run(a, "run-a"); dv.add_run(b, "run-b")
    inner = Inner()
    return demo.mount(inner), inner, a, b


@pytest.mark.parametrize("path", ["/runs/run-b", "/reports/run-b", "/evidence/run-b", "/evidence/run-b/screenshots/1/after", "/runs/run-b/stream"])
def test_a_visitor_never_reaches_another_visitors_run_with_a_login_or_a_key_or_nothing(two, path):
    app, inner, a, b = two
    assert call(app, "GET", path, auth=login(a)).status_code == 403
    assert call(app, "GET", path, key=a).status_code == 403
    assert call(app, "GET", path).status_code == 403
    assert inner.calls == []
    assert call(app, "GET", path, key=b).status_code == 403  # an address is never a credential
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
    class Claiming(Inner):
        async def __call__(self, scope, receive, send):
            if scope["method"] == "POST":
                dv.claim_job("job-a")  # as folder_runs.start does, before the response exists
            await super().__call__(scope, receive, send)
    inner = Claiming({"id": "job-a", "status": "pending"})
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


def run_object(run_id):
    return SimpleNamespace(run_id=run_id, abort_requested=False, revoked=False)


def claimed(visitor, run_id, now=0):
    token = dv.CURRENT.set(visitor)
    try:
        run = run_object(run_id)
        dv.claim(run, now=now)
        return run
    finally:
        dv.CURRENT.reset(token)


def test_a_run_is_owned_from_its_creation_with_no_response_involved():
    a = dv.register()
    claimed(a, "starting")
    app = demo.mount(Inner())
    assert call(app, "GET", "/evidence/starting").status_code == 403
    assert dv.owner("starting") == a


def test_a_request_outside_a_visitor_claims_nothing():
    dv.claim(run_object("customer"))
    assert dv.owner("customer") is None


def test_an_idle_visitor_is_deleted_entirely_and_a_running_test_restarts_the_clock():
    a = dv.register(now=0)
    claimed(a, "r1"); dv.add_job(a, "j1")
    active_runs["r1"], active_evidence["r1"], RUNS["j1"] = object(), object(), {"status": "completed"}
    assert dv.sweep(now=dv.IDLE + 1) == [] and dv.known(a)  # still running
    dv.finished("r1", now=dv.IDLE + 10)
    assert dv.sweep(now=2 * dv.IDLE) == [] and dv.known(a)  # idle time counts from the test's end
    assert dv.sweep(now=2 * dv.IDLE + 10) == ["r1"]
    assert not dv.known(a) and dv.owner("r1") is None
    assert "r1" not in active_runs and "r1" not in active_evidence and "j1" not in RUNS


def test_a_visitor_with_a_running_task_is_never_deleted_however_long_it_takes():
    a = dv.register(now=0)
    claimed(a, "r1")
    assert dv.sweep(now=10 ** 9) == [] and dv.owner("r1") == a


def test_a_visitor_who_left_during_admission_never_makes_a_readable_run():
    run = claimed("left-while-waiting", "late")
    assert run.abort_requested and dv.owner("late") == "left-while-waiting"
    app = demo.mount(Inner())
    assert call(app, "GET", "/evidence/late").status_code == 403
    token = dv.CURRENT.set("left-too")
    try:
        assert dv.claim_job("j") is True
    finally:
        dv.CURRENT.reset(token)


def test_a_claimed_run_without_a_task_is_released_when_the_start_ends():
    a = dv.register()

    @dv.settles
    async def start():
        dv.claim(run_object("no-task"))
    token = dv.CURRENT.set(a)
    try:
        asyncio.run(start())
    finally:
        dv.CURRENT.reset(token)
    assert dv.VISITORS[a]["running"] == set() and dv.VISITORS[a]["starting"] == set()


def test_sign_out_ends_access_at_once_and_the_data_goes_when_the_task_has_ended(two):
    app, inner, a, _b = two
    run = claimed(a, "live", now=time.time())
    seen = []
    original, dv.scrub = dv.scrub, seen.append
    try:
        assert call(app, "POST", "/demo/leave", auth=login(a)).json() == {"left": True}
        assert run.abort_requested and run.revoked
        assert call(app, "GET", "/evidence/live", key=a).status_code == 403  # already revoked, though it is stopping
        assert call(app, "GET", "/evidence/live").status_code == 403        # and not public either
        assert call(app, "GET", "/applications", auth=login(a)).status_code == 401
        assert dv.owner("live") == a  # kept until no writer is left
        dv.finished("live")
        assert sorted(dv.sweep()) == ["live", "run-a"]
    finally:
        dv.scrub = original


def test_a_run_claimed_after_sign_out_is_stopped_before_it_starts():
    a = dv.register()
    dv.VISITORS[a]["revoked"] = True
    run = claimed(a, "late", now=time.time())
    assert run.abort_requested and run.revoked


def test_a_demo_login_cannot_register_a_browser_session():
    from backend import browser_sessions
    user = SimpleNamespace(org_id="o", role="demo")
    org, why = asyncio.run(browser_sessions.claim("s1", "Bearer x", check=lambda a: user))
    assert org is None and "demo" in why and "s1" not in browser_sessions.owners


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


def test_a_write_from_a_draining_old_worker_is_cleared_by_the_repeating_purge(tmp_path, monkeypatch):
    from backend import db
    from backend.db.models import Organization, Run, RunStep
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(tmp_path / "e.db"))
    monkeypatch.setenv("RUNROBIN_USE_DB", "true")
    db.reset_engine(); db.init_db()
    s = next(db.get_db())
    s.add_all([Organization(id="d", name="Demo", slug="testrobin-demo"), Organization(id="c", name="Customer", slug="c")]); s.flush()
    s.add_all([Run(id="late", org_id="d", status="completed", result_summary={"passed": 1}),
               Run(id="real", org_id="c", status="completed", result_summary={"passed": 1})]); s.flush()
    s.add_all([RunStep(run_id="late", step_order=1, action_type="click", result={"shot": "x"}),
               RunStep(run_id="real", step_order=1, action_type="click", result={"shot": "y"})]); s.commit(); s.close()
    dv.clean_stored()
    s = next(db.get_db())
    assert [r.run_id for r in s.query(RunStep).all()] == ["real"]
    assert s.query(Run).filter_by(id="late").one().result_summary is None
    assert s.query(Run).filter_by(id="real").one().result_summary == {"passed": 1}
    s.close(); db.reset_engine()


def test_a_visitors_run_is_not_mirrored_to_the_database(monkeypatch):
    from backend import main
    a = dv.register()
    dv.add_run(a, "mine")
    calls = []
    monkeypatch.setattr(main, "_mirror_run_status_to_db", lambda *x: calls.append(x))
    monkeypatch.setattr(main, "push_run_event", lambda r: None)
    record = SimpleNamespace(finalize=lambda **k: None)
    run = SimpleNamespace(run_id="mine", to_dict=lambda: {})
    main._finalize_run(run, record, "mine", "mine")
    assert calls == []


def test_entering_twice_makes_two_visitors(monkeypatch):
    user = SimpleNamespace(id="u", org_id="o", email="e", role="demo", is_active=True, to_dict=lambda: {"id": "u"})
    import backend.db, backend.db.queries, backend.audit
    monkeypatch.setattr(backend.db, "use_db", lambda: True)
    monkeypatch.setattr(backend.db, "get_db", lambda: iter([SimpleNamespace(close=lambda: None)]))
    monkeypatch.setattr(backend.db.queries, "get_user_by_email", lambda db, e: user)
    monkeypatch.setattr(backend.audit, "log_action", lambda *a, **k: None)
    first, second = demo.enter(), demo.enter()
    one, two = (auth_local.decode_access_token(json.loads(r.body)["token"])["visitor"] for r in (first, second))
    assert one != two and dv.known(one) and dv.known(two)
