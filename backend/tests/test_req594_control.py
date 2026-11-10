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

from backend import activity, control
from backend.tests.test_req597_deploy_keys import AGENTS, BASE, DEPLOY, fake, run, task_secrets  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
CREDENTIAL = "fedcba9876543210" * 4   # made up, 64 lowercase hex characters
NO_WORK = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}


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
                                  "/auth/login", "/test-cases/compile-text"])
def test_a_persons_request_counts_as_use(path):
    assert activity.counts_as_use(scope(path))


@pytest.mark.parametrize("sc", [
    scope("/health"), scope("/_control/quiescence"), scope("/_wake"), scope("/_wake/status"),
    scope("/mcp/abc"), scope("/a2a"), scope("/a2a/x"), scope("/.well-known/agent-card.json"),
    scope("/runs/r1/stream"), scope("/ws", kind="websocket"), {"type": "lifespan"},
    scope("/runs/r1", headers=[(b"x-testrobin-background", b"1")]),
    scope("/sessions", headers=[(b"X-TestRobin-Background", b"1")])])
def test_health_control_wake_agents_streams_websockets_and_background_polls_do_not(sc):
    assert not activity.counts_as_use(sc)


def test_the_wrapper_records_use_on_arrival_and_passes_every_request_on(monkeypatch):
    monkeypatch.setattr(activity, "_last", 1000.0)
    reached = []
    app = activity.mount(inner_app(reached))
    call(app, scope("/health"))
    call(app, scope("/runs/r1", headers=[(b"x-testrobin-background", b"1")]))
    assert activity.last_activity() == 1000.0
    call(app, scope("/runs"))
    assert activity.last_activity() > 1000.0 and reached == ["/health", "/runs/r1", "/runs"]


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
    assert status(sent) == 200 and body(sent) == {"ready": True}
    app, _ = controlled(ready=lambda: False)
    assert status(call(app, asking("/_control/ready"))) == 503


def test_a_database_failure_is_not_ready_and_logs_only_its_type(caplog):
    def broken():
        raise RuntimeError("connection to db.example failed with password hunter2")
    app, _ = controlled(ready=broken)
    with caplog.at_level(logging.WARNING, logger="testrobin"):
        sent = call(app, asking("/_control/ready"))
    assert status(sent) == 503 and body(sent) == {"ready": False}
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
    app_jsx = (ROOT / "dashboard" / "app.jsx").read_text()
    assert 'const BACKGROUND = { headers: { "X-TestRobin-Background": "1" } };' in app_jsx
    for call_site in ("authFetch(`${API_BASE}/sessions`, BACKGROUND)", "authFetch(`${API_BASE}/runs/${runId}`, BACKGROUND)",
                      "authFetch(`${API_BASE}/evidence/${runId}`, BACKGROUND)"):
        assert call_site in app_jsx
    assert app_jsx.count("authFetch(`${API_BASE}/sessions`, BACKGROUND)") == 2   # the two interval polls
    assert not re.search(r"authFetch\(`\$\{API_BASE\}/evidence/\$\{runId\}`\)", app_jsx)
    # the one unmarked /sessions call picks the transport when a person starts a run: that is use
    unmarked = [m.start() for m in re.finditer(r"authFetch\(`\$\{API_BASE\}/sessions`\)", app_jsx)]
    assert len(unmarked) == 1 and "pick the transport" in app_jsx[max(0, unmarked[0] - 400):unmarked[0]]
    folders = (ROOT / "dashboard" / "folders.jsx").read_text()
    assert 'json("/folder-runs/" + run.id, { headers: { "X-TestRobin-Background": "1" } })' in folders


# --- the deploy ---------------------------------------------------------------------------------------------

def test_the_deploy_gives_the_controllers_credential_only_when_it_exists(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS)
    assert r.returncode == 0, r.stderr
    assert "control: off" in r.stdout and "CONTROL_SECRET" not in task_secrets(fake)
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["CONTROL_SECRET"])
    assert r.returncode == 0, r.stderr
    assert "control: on" in r.stdout
    expected = BASE + ["CONTROL_SECRET"] + AGENTS  # the agents' settings stay last
    assert task_secrets(fake) == expected
