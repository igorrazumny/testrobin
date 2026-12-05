"""REQ-594 phase 2 step 3a: what counts as use (backend/activity.py) and the controller's read-only answers
(backend/control.py), driven as ASGI apps; the dashboard's polls marked as background; the deploy giving the
app the controller's credential only when it exists.
"""
import asyncio
import json
import logging
import re
from pathlib import Path

import pytest

import jwt

from backend import activity, auth_local, control
from backend.tests.test_req597_deploy_keys import AGENTS, BASE, DEPLOY, fake, run, task_secrets  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
CREDENTIAL = "fedcba9876543210" * 4   # made up, 64 lowercase hex characters
NO_WORK = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}
LOGIN = (b"authorization", ("Bearer " + auth_local.create_access_token("u1", "o1", "tester@example.com", "member")).encode())
_CLAIMS = {"sub": "u1", "org_id": "o1", "email": "tester@example.com", "role": "member"}
EXPIRED = jwt.encode({**_CLAIMS, "exp": 1}, auth_local.JWT_SECRET, algorithm="HS256")
FOREIGN = jwt.encode({**_CLAIMS, "exp": 4102444800}, "a-key-that-is-not-testrobins", algorithm="HS256")


def scope(path="/", method="GET", headers=(), kind="http"):
    return {"type": kind, "path": path, "method": method, "headers": list(headers), "query_string": b"",
            "client": ("172.31.1.1", 1), "server": ("172.31.1.2", 8080), "asgi": {"version": "3.0"}}


def call(app, sc):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    asyncio.run(app(sc, receive, send))
    return sent


def status(sent):
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def body(sent):
    return json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))


def inner_app(reached):
    async def inner(sc, receive, send):
        reached.append(sc["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})
    return inner


# --- what counts as use -----------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/demo", "/runs", "/runs/r1", "/evidence/r1", "/reports/r1", "/folders",
                                  "/sessions", "/test-cases/compile-text"])
def test_a_persons_request_with_a_valid_login_counts_as_use(path):
    assert activity.counts_as_use(scope(path, headers=[LOGIN]))


@pytest.mark.parametrize("login", [None, b"Bearer not-a-token", b"Basic dXNlcjpwYXNz", ("Bearer " + EXPIRED).encode(),
                                   ("Bearer " + FOREIGN).encode(), LOGIN[1][len(b"Bearer "):]])
@pytest.mark.parametrize("path, method", [("/", "GET"), ("/.env", "GET"), ("/wp-login.php", "GET"),
                                          ("/robots.txt", "GET"), ("/favicon.ico", "GET"), ("/sessions", "GET"),
                                          ("/traces", "GET"), ("/auth/login", "POST"), ("/", "OPTIONS")])
def test_a_request_without_a_valid_login_is_not_use(path, method, login):
    """Scanners, crawlers, link previews and failed sign-ins are nobody's use."""
    assert not activity.counts_as_use(scope(path, method=method, headers=[(b"authorization", login)] if login else []))


@pytest.mark.parametrize("sc", [
    scope("/health"), scope("/_control/quiescence"), scope("/_wake"), scope("/_wake/status"),
    scope("/mcp/abc"), scope("/a2a"), scope("/a2a/x"), scope("/.well-known/agent-card.json"),
    scope("/runs/r1/stream"), scope("/ws", kind="websocket"), {"type": "lifespan"},
    scope("/runs/r1", headers=[(b"x-testrobin-background", b"1")]),
    scope("/sessions", headers=[(b"X-TestRobin-Background", b"1")])])
def test_health_control_wake_agents_streams_websockets_and_background_polls_do_not_even_with_a_login(sc):
    assert not activity.counts_as_use({**sc, "headers": list(sc.get("headers") or []) + [LOGIN]})


def test_the_wrapper_records_use_on_arrival_and_passes_every_request_on(monkeypatch):
    monkeypatch.setattr(activity, "_last", 1000.0)
    reached = []
    app = activity.mount(inner_app(reached))
    call(app, scope("/health"))
    call(app, scope("/runs/r1", headers=[(b"x-testrobin-background", b"1"), LOGIN]))
    call(app, scope("/runs"))                                   # no login: a probe, not a person
    assert activity.last_activity() == 1000.0
    call(app, scope("/runs", headers=[LOGIN]))
    assert activity.last_activity() > 1000.0 and reached == ["/health", "/runs/r1", "/runs", "/runs"]


def test_the_activity_time_never_goes_backwards(monkeypatch):
    monkeypatch.setattr(activity, "_last", 5000.0)
    activity.touch(4000.0)
    assert activity.last_activity() == 5000.0 and activity.idle_seconds(now=5100.0) == 100.0


# --- the controller's paths -------------------------------------------------------------------------------

def controlled(credential=CREDENTIAL, counts=None, ready=lambda: True):
    reached = []
    app = control.mount(inner_app(reached), credential=credential,
                        work_counts=lambda: dict(counts or NO_WORK), ready=ready)
    return app, reached


def asking(path, credential=CREDENTIAL, method="GET"):
    return scope(path, method=method, headers=[(b"x-testrobin-control", credential.encode())] if credential else [])


@pytest.mark.parametrize("sent", [None, "", "0" * 64, CREDENTIAL[:-1], CREDENTIAL + "0"])
def test_without_the_right_credential_the_paths_do_not_exist(sent):
    app, reached = controlled()
    for path in ("/_control/quiescence", "/_control/ready", "/_control/anything"):
        assert status(call(app, asking(path, credential=sent))) == 404
    assert reached == []


@pytest.mark.parametrize("configured", ["", "short", CREDENTIAL.upper()])
def test_without_a_usable_configured_credential_the_paths_do_not_exist(configured, caplog):
    with caplog.at_level(logging.INFO, logger="testrobin"):
        app, reached = controlled(credential=configured)
    assert status(call(app, asking("/_control/quiescence"))) == 404
    assert "Control off" in caplog.text or "Control OFF" in caplog.text


def test_the_credential_as_ssm_stores_it_with_its_newline_is_the_credential():
    app, _ = controlled(credential=CREDENTIAL + "\n")
    assert status(call(app, asking("/_control/quiescence"))) == 200


def test_only_reads_are_answered():
    app, _ = controlled()
    assert status(call(app, asking("/_control/quiescence", method="POST"))) == 404


def test_other_paths_pass_through_untouched():
    app, reached = controlled()
    call(app, scope("/runs"))
    call(app, scope("/_controlx"))
    assert reached == ["/runs", "/_controlx"]


# --- the production answers themselves, not stand-ins ---------------------

def test_the_real_work_counts_follow_the_slot_the_browser_and_the_tasks(monkeypatch):
    from backend import execution_slots
    from backend.headless_driver import RESERVED
    monkeypatch.setattr(activity, "_last", activity._last)
    assert control.work() == NO_WORK
    lease = execution_slots.acquire()
    try:
        assert control.work() == dict(NO_WORK, admission_held=True)
    finally:
        execution_slots.release(lease)
    marker = object()
    RESERVED.add(marker)
    try:
        assert control.work() == dict(NO_WORK, browser_reserved=True)
    finally:
        RESERVED.discard(marker)

    async def main():
        gate = asyncio.Event()
        task = execution_slots.spawn(gate.wait())
        during = control.work()["run_tasks"]
        gate.set()
        await task
        await asyncio.sleep(0)
        return during, control.work()["run_tasks"]
    assert asyncio.run(main()) == (1, 0)


@pytest.fixture
def sqlite_engine(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend import db as dbmod
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    session = sessionmaker(bind=engine)
    monkeypatch.setattr(dbmod, "get_db", lambda: iter([session()]))
    yield engine, session
    engine.dispose()


def test_the_real_readiness_reads_any_organization_not_only_the_demos(sqlite_engine, caplog):
    from backend.db.models import Base, Organization
    engine, session = sqlite_engine
    app = control.mount(inner_app([]), credential=CREDENTIAL, work_counts=lambda: dict(NO_WORK))  # the real ready
    with caplog.at_level(logging.WARNING, logger="testrobin"):
        sent = call(app, asking("/_control/ready"))          # no tables: the read fails, by its type only
    assert status(sent) == 200 and body(sent) == {"ready": False, "task": None, "start": None} and "OperationalError" in caplog.text
    Base.metadata.create_all(engine)
    assert control.known_record_present() is False
    with session() as s:
        s.add(Organization(name="A customer", slug="customer"))   # no demo organization
        s.commit()
    assert control.known_record_present() is True
    assert body(call(app, asking("/_control/ready"))) == {"ready": True, "task": None, "start": None}


def test_quiescent_only_with_no_work_and_two_hours_without_activity(monkeypatch):
    app, _ = controlled()
    monkeypatch.setattr(activity, "_last", 0.0)   # long ago
    answer = body(call(app, asking("/_control/quiescence")))
    assert answer["quiescent"] is True and answer["work"] == NO_WORK and answer["idle_seconds"] >= 7200
    activity.touch()
    assert body(call(app, asking("/_control/quiescence")))["quiescent"] is False


@pytest.mark.parametrize("busy", [{"admission_held": True}, {"browser_reserved": True}, {"run_tasks": 1}])
def test_work_running_is_never_quiescent_and_counts_as_activity_now(monkeypatch, busy):
    monkeypatch.setattr(activity, "_last", 0.0)
    app, _ = controlled(counts=dict(NO_WORK, **busy))
    answer = body(call(app, asking("/_control/quiescence")))
    assert answer["quiescent"] is False and answer["idle_seconds"] < 5
    # the run ends: the two hours start from the last moment it was seen running
    app, _ = controlled()
    assert body(call(app, asking("/_control/quiescence")))["quiescent"] is False


def test_asking_does_not_count_as_use(monkeypatch):
    monkeypatch.setattr(activity, "_last", 0.0)
    app = activity.mount(controlled()[0])
    call(app, asking("/_control/quiescence"))
    call(app, asking("/_control/ready"))
    assert activity.last_activity() == 0.0


def test_ready_reads_the_known_record_and_says_nothing_else():
    app, _ = controlled(ready=lambda: True)
    sent = call(app, asking("/_control/ready"))
    assert status(sent) == 200 and body(sent) == {"ready": True, "task": None, "start": None}
    app, _ = controlled(ready=lambda: False)
    sent = call(app, asking("/_control/ready"))    # 200, never 503 (REQ-594 clause 6 as clarified)
    assert status(sent) == 200 and body(sent) == {"ready": False, "task": None, "start": None}


def test_a_database_failure_is_not_ready_and_logs_only_its_type(caplog):
    def broken():
        raise RuntimeError("connection to db.example failed with password hunter2")
    app, _ = controlled(ready=broken)
    with caplog.at_level(logging.WARNING, logger="testrobin"):
        sent = call(app, asking("/_control/ready"))
    assert status(sent) == 200 and body(sent) == {"ready": False, "task": None, "start": None}
    assert "RuntimeError" in caplog.text and "hunter2" not in caplog.text and "db.example" not in caplog.text


def test_the_credential_is_never_logged_or_answered(caplog):
    with caplog.at_level(logging.DEBUG):
        app, _ = controlled()
        for path in ("/_control/quiescence", "/_control/ready", "/_control/x"):
            sent = call(app, asking(path))
            assert CREDENTIAL not in json.dumps(body(sent))
    assert CREDENTIAL not in caplog.text


def test_the_wrappers_sit_inside_the_origin_check():
    lines = [line.strip() for line in (ROOT / "backend" / "asgi.py").read_text().splitlines() if line.strip().startswith("app = ")]
    assert lines[-3:] == ["app = control.mount(app)", "app = activity.mount(app)", "app = origin_guard.mount(app)"]


# --- the dashboard's automatic refreshes mark themselves ----------------------------------------------------

def test_every_automatic_poll_of_the_dashboard_marks_itself_as_background():
    # the page's own scripts: app.jsx and, since the split of 2026-11-18, the panels moved out of it (panels.jsx)
    app_jsx = (ROOT / "dashboard" / "app.jsx").read_text() + "\n" + (ROOT / "dashboard" / "panels.jsx").read_text()
    assert 'const BACKGROUND = { headers: { "X-TestRobin-Background": "1" } };' in app_jsx
    for call_site in ("authFetch(`${API_BASE}/sessions`, BACKGROUND)", "authFetch(`${API_BASE}/runs/${runId}`, BACKGROUND)",
                      "authFetch(`${API_BASE}/evidence/${runId}`, BACKGROUND)"):
        assert call_site in app_jsx
    assert app_jsx.count("authFetch(`${API_BASE}/sessions`, BACKGROUND)") == 2   # the two interval polls
    assert not re.search(r"authFetch\(`\$\{API_BASE\}/evidence/\$\{runId\}`\)", app_jsx)
    # REQ-481 clause 7b: asking for an ended run's evidence state, and asking again while it is being saved, is not use
    assert 'authFetch(`${API_BASE}/evidence/${runId}/state`, { headers: { "X-TestRobin-Background": "1" } })' in app_jsx
    assert len(re.findall(r"/evidence/\$\{runId\}/state", app_jsx)) == 1
    # the one unmarked /sessions call picks the transport when a person starts a run: that is use
    unmarked = [m.start() for m in re.finditer(r"authFetch\(`\$\{API_BASE\}/sessions`\)", app_jsx)]
    assert len(unmarked) == 1 and "pick the transport" in app_jsx[max(0, unmarked[0] - 400):unmarked[0]]
    folders = (ROOT / "dashboard" / "folders.jsx").read_text()
    assert 'json("/folder-runs/" + run.id, { headers: { "X-TestRobin-Background": "1" } })' in folders
    # REQ-481 clause 8: reading a test case's newest stored run, and reading it again while it runs, is not use
    assert 'json("/runs/" + id, { headers: { "X-TestRobin-Background": "1" } })' in folders
    assert len(re.findall(r'json\("/runs/"', folders)) == 1


# --- the deploy ---------------------------------------------------------------------------------------------

def test_the_deploy_requires_the_controllers_credential_and_gives_it(fake):
    """REQ-594 b2.4 (the adapter's contract, section 9, v .17): the credential is required; without it nothing changes."""
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["ORIGIN_TLS_PAIR"], required=False)
    assert r.returncode == 1 and "SSM /testrobin/CONTROL_SECRET" in r.stderr and not (fake / "taskdef.json").exists()
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["CONTROL_SECRET", "ORIGIN_TLS_PAIR"])
    assert r.returncode == 0, r.stderr
    assert "control: on" in r.stdout
    expected = BASE + ["CONTROL_SECRET", "ORIGIN_TLS_PAIR"] + AGENTS  # the agents' settings stay last
    assert task_secrets(fake) == expected


# --- work starting and ending is activity where it happens ----------------------

class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def test_the_admission_slot_taken_and_released_is_activity(monkeypatch):
    from backend import execution_slots
    clock = Clock(1000.0)
    monkeypatch.setattr(activity, "_now", clock)
    monkeypatch.setattr(activity, "_last", 0.0)
    lease = execution_slots.acquire()
    assert activity.last_activity() == 1000.0
    clock.t = 1500.0
    execution_slots.release(lease)
    assert activity.last_activity() == 1500.0


def test_a_run_task_that_starts_and_ends_between_two_questions_still_counts(monkeypatch):
    from backend import execution_slots
    clock = Clock(10000.0)
    monkeypatch.setattr(activity, "_now", clock)
    monkeypatch.setattr(activity, "_last", 0.0)

    async def run():
        clock.t = 10059.0  # the run ends 59 s later; nobody asked in between
    async def main():
        task = execution_slots.spawn(run())
        await task
        await asyncio.sleep(0)   # the done callback runs
    asyncio.run(main())
    assert activity.last_activity() == 10059.0 and execution_slots.task_count() == 0
    app, _ = controlled()       # no work now
    clock.t = 10059.0 + 7199
    assert body(call(app, asking("/_control/quiescence")))["quiescent"] is False
    clock.t = 10059.0 + 7200
    assert body(call(app, asking("/_control/quiescence")))["quiescent"] is True


def test_a_three_hour_run_with_the_controller_away_is_followed_by_two_full_hours(monkeypatch):
    from backend import execution_slots
    clock = Clock(0.0)
    monkeypatch.setattr(activity, "_now", clock)
    monkeypatch.setattr(activity, "_last", 0.0)
    lease = execution_slots.acquire()          # the run starts at 0; no question for three hours
    clock.t = 3 * 3600.0
    execution_slots.release(lease)             # it ends at 3 h
    app, _ = controlled()
    clock.t = 3 * 3600.0 + 7199
    answer = body(call(app, asking("/_control/quiescence")))
    assert answer["quiescent"] is False and answer["idle_seconds"] == 7199
    clock.t = 3 * 3600.0 + 7200
    assert body(call(app, asking("/_control/quiescence")))["quiescent"] is True


def test_testrobins_browser_reserved_and_freed_is_activity(monkeypatch):
    from backend import headless_driver
    clock = Clock(2000.0)
    monkeypatch.setattr(activity, "_now", clock)
    monkeypatch.setattr(activity, "_last", 0.0)
    driver = headless_driver.HeadlessDriver(run_id="req594-step3a")
    try:
        assert activity.last_activity() == 2000.0 and driver in headless_driver.RESERVED
        async def no_teardown():
            return None
        monkeypatch.setattr(driver, "_stop", no_teardown)
        clock.t = 2600.0
        asyncio.run(driver.stop())
        assert activity.last_activity() == 2600.0 and driver not in headless_driver.RESERVED
    finally:
        headless_driver.RESERVED.discard(driver)


# --- every automatic request of the dashboard is marked --------------------------

def _function(source, start):
    """The text of the arrow function that begins at `start`, by matching braces."""
    i = source.index(start)
    depth, j = 0, source.index("{", i)
    while True:
        if source[j] == "{":
            depth += 1
        elif source[j] == "}":
            depth -= 1
            if depth == 0:
                return source[i:j + 1] + ";"
        j += 1


NODE_HARNESS = r"""
const calls = [];
let replies = [];
const queue = [];
const API_BASE = "";
const _signingOut = false;
const runOutcome = d => d.status;
const noteCase = () => {};
const setTimeout = (fn) => { queue.push(fn); };
const authFetch = (url, opts = {}) => { calls.push({ url, background: ((opts.headers || {})["X-TestRobin-Background"] || null) });
  const r = replies.shift() || { json: () => Promise.reject(new Error("not json")) }; return Promise.resolve(r); };
BACKGROUND_DEF
FOLLOW_DEF
FETCH_DEF
(async () => {
  replies = [{ json: () => Promise.reject(new Error("not json")) },
             { json: () => Promise.resolve({ run_id: "r1", status: "running" }) },
             { json: () => Promise.resolve({ run_id: "other" }) }];
  followCaseRun("c1", "r1", 1);
  for (let k = 0; k < 4; k++) { await new Promise(r => global.setImmediate(r)); const next = queue.shift(); if (next) next(); }
  await new Promise(r => global.setImmediate(r));
  const follow = calls.splice(0);
  replies = [{ status: 202 }, { status: 202 }, { status: 200 }];
  globalThis.__realSetTimeout = null;
  await fetchReport("r9");
  console.log(JSON.stringify({ follow, report: calls }));
})();
"""


def test_the_runs_own_follow_up_and_the_reports_retries_are_marked_as_background():
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node is needed to run the dashboard's functions")
    src = (ROOT / "dashboard" / "app.jsx").read_text()
    background = next(line for line in src.splitlines() if line.startswith("const BACKGROUND = "))
    follow = _function(src, "const followCaseRun = (caseId, id, order) =>")
    fetch_report = _function(src, "const fetchReport = async (runId) =>")
    # fetchReport waits with setTimeout(r, 3000); the harness's setTimeout queues instead, so resolve at once there
    fetch_report = fetch_report.replace("await new Promise(r => setTimeout(r, 3000));", "await Promise.resolve();")
    script = NODE_HARNESS.replace("BACKGROUND_DEF", background).replace("FOLLOW_DEF", follow).replace("FETCH_DEF", fetch_report)
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert len(result["follow"]) >= 3 and all(c["background"] == "1" for c in result["follow"])  # retries included
    assert [c["background"] for c in result["report"]] == [None, "1", "1"]  # the person's click, then automatic retries


TIMERS = {  # every timer in the dashboard, and what it does; a new one must be added here, classified
    "dashboard/folders.jsx": {"setInterval(() => poll(), 500)": "background poll (marked)",
                              "if (status === \"running\") setTimeout(() => { if (current()) readStored(tc, asked); }, 5000)":
                                  "REQ-481 clause 8: a stored run that still reads running is read again, marked",
                              "setTimeout(() => URL.revokeObjectURL(url), 0)": "no request"},
    "dashboard/app.jsx": {"if (++misses < 120) setTimeout(tick, 1000)": "followCaseRun, marked",
                          "if (status === \"running\") setTimeout(tick, 1000)": "followCaseRun, marked",
                          "if (!_signingOut) setTimeout(tick, 1000)": "followCaseRun, marked",
                          "const t = setTimeout(() => {": "the editor's debounced draft save: a person typing, use",
                          "const iv = setInterval(check, 5000)": "sessions poll, marked",
                          "pollHandle = setInterval(async () => {": "run poll, marked",
                          "await new Promise(r => setTimeout(r, 3000))": "report retries, marked",
                          "const iv = setInterval(check, 3000)": "sessions poll, marked",
                          "const iv = setInterval(fetchEvidence, 1000)": "evidence poll, marked"},
    "dashboard/panels.jsx": {"reject(new Error(\"Save timed out": "no request",
                             "setTimeout(() => URL.revokeObjectURL(url), 0)": "no request",
                             "saveTimerRef.current = setTimeout(() => setSaveStatus(null), 2000)": "no request",
                             "if (got.state === \"saving\" && ++asks < 120) timer = setTimeout(ask, 5000)":
                                 "REQ-481 clause 7b: an evidence state that reads being saved is asked again, marked"}}


def test_every_script_of_the_dashboard_is_in_the_timers_list():
    """A script added to the page (as panels.jsx was) must be listed, or its timers would go unclassified unseen."""
    scripts = {"dashboard/" + p.name for p in (ROOT / "dashboard").glob("*.jsx")}
    assert scripts == set(TIMERS), f"list these scripts in TIMERS: {sorted(scripts - set(TIMERS))}"


def test_every_timer_of_the_dashboard_is_classified():
    for name, known in TIMERS.items():
        lines = [line for line in (ROOT / name).read_text().splitlines() if "setTimeout(" in line or "setInterval(" in line]
        unknown = [line.strip() for line in lines if not any(k in line for k in known)]
        assert not unknown, f"classify these timers in {name} (a request they make must be marked as background): {unknown}"
        assert len(lines) == len(known), f"{name}: {len(lines)} timers, {len(known)} classified"
