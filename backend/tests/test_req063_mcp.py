"""REQ-063: TestRobin's MCP server (backend/mcp_server.py).

The tools are called through the MCP SDK's own client, in memory, against a stand-in
for the app's engine (`World`) that uses the real ExecutionRun, StepResult and
EvidenceRecord. The secret address, the lifespan wiring and the "not found" answers are
checked over HTTP against mount() with a stand-in for the rest of the app. The deploy's
MCP block runs as itself against a stand-in for the aws command. The wiring to
backend.main (main_backend) is not importable under test; the live check covers it.
"""
import asyncio
import io
import json
import logging
import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from starlette.responses import JSONResponse

from backend import agent_runs, mcp_server
from backend.evidence import EvidenceRecord
from backend.orchestrator import ExecutionRun, RunStatus, StepResult, StepStatus, run_status_is_terminal

ORG = "org-1"
SECRET = "Gq8x0_Zr2-LwQ7mN4kV9pT1sY6uB3dHc5eFa"  # 36 URL-safe characters, made up
OPEN = "Open https://example.com"
EMAIL = "igor@example.com"


class World:
    """Stands in for backend.main: compiles, starts headless runs, keeps runs and evidence."""

    def __init__(self, compile_delay=0.0, register=True):
        self.runs, self.evidence, self.compiled, self.started = {}, {}, [], []
        self.compile_delay, self.register = compile_delay, register
        self.dashboard = set()  # headless starts from the dashboard whose browser is starting
        self.backend = agent_runs.Backend(user=lambda: (ORG, "Bearer t"), compile=self.compile,
                                          start=self.start, runs=self.runs, evidence=self.evidence,
                                          reserved=self.reserved)
        self.runner = agent_runs.Runner(self.backend)

    def reserved(self):
        """As headless_driver.RESERVED: a headless start holds the browser until its run is over."""
        if self.dashboard:
            return True
        for run_id, *_ in self.started:
            run, record = self.runs.get(run_id), self.evidence.get(run_id)
            over = ((run is not None and run_status_is_terminal(run.status))
                    or (record is not None and record.finished_at is not None))
            if not over:
                return True
        return False

    def compile(self, text, title, authorization):
        time.sleep(self.compile_delay)
        self.compiled.append((text, title, authorization))
        return [{"step_number": i, "description": t, "user_text": t} for i, t in enumerate(text.splitlines(), 1)]

    async def start(self, steps, title, text, authorization, source):
        run_id = f"run-{len(self.started) + 1}"
        self.started.append((run_id, steps, title, text, authorization, source))
        self.evidence[run_id] = EvidenceRecord(run_id, title, "mcp")
        if self.register:  # False: the run's browser is still starting, so it is not in runs yet
            run = ExecutionRun(run_id, "mcp-x", steps, title=title, org_id=ORG, script_text=text)
            run.headless, run.status = True, RunStatus.RUNNING
            self.runs[run_id] = run
        return run_id


def _session(world, fn):
    async def go():
        async with create_connected_server_and_client_session(mcp_server.build(world.runner)) as s:
            return await fn(s)
    return asyncio.run(go())


async def _call(s, tool, **args):
    r = await s.call_tool(tool, args)
    return r.isError, r.content[0].text


def _step(n, status, text, summary="", error=None):
    r = StepResult(n)
    r.status, r.action_sent, r.error = status, {"user_text": text}, error
    r.result_data = {"status": "done", "step_summary": summary,
                     "evidence": {"before_screenshot": "data:image/png;base64,iVBORw0KGgo="}}
    return r


# --- the tools ---


def test_two_tools_whose_descriptions_teach_how_to_write_a_test():
    tools = {t.name: t for t in _session(World(), lambda s: s.list_tools()).tools}
    assert set(tools) == {"run_test", "get_test_result"}
    doc = tools["run_test"].description
    for phrase in ("plain English", "one action or check per line, at most 30 lines", "Open https://",
                   "Never CSS selectors", "public web pages only", "One test runs at a time",
                   "get_test_result"):
        assert phrase in doc
    assert tools["run_test"].inputSchema["required"] == ["steps"]
    assert tools["get_test_result"].inputSchema["required"] == ["test_id"]
    assert tools["get_test_result"].annotations.readOnlyHint is True


def test_a_test_starts_with_the_compiled_steps_in_testrobins_browser():
    w = World()
    err, text = _session(w, lambda s: _call(s, "run_test", steps=f"\n {OPEN} \n\nClick 'More'\n", title="Demo"))
    assert not err and "run-1" in text and "get_test_result" in text
    assert w.compiled == [(f"{OPEN}\nClick 'More'", "Demo", "Bearer t")]
    run_id, steps, title, script, authorization, source = w.started[0]
    assert (title, script, authorization, source) == ("Demo", f"{OPEN}\nClick 'More'", "Bearer t", "mcp")
    assert [s["user_text"] for s in steps] == [OPEN, "Click 'More'"]


def test_a_test_without_a_title_is_named_as_an_mcp_test():
    w = World()
    err, _ = _session(w, lambda s: _call(s, "run_test", steps=f"{OPEN}\nClick 'More'"))
    assert not err and w.started[0][2] == "MCP test (2 steps)"


def test_no_steps_or_more_than_30_are_refused_and_nothing_starts():
    w = World()
    many = "\n".join(f"Click 'Button {i}'" for i in range(31))

    async def go(s):
        return [await _call(s, "run_test", steps=x) for x in ("", " \n \n", many)]
    empty, blank, too_many = _session(w, go)
    assert empty[0] and blank[0] and "no steps" in empty[1] and "no steps" in blank[1]
    assert too_many[0] and "31 steps" in too_many[1] and "at most 30" in too_many[1]
    assert w.compiled == [] and w.started == []
    err, _ = _session(w, lambda s: _call(s, "run_test", steps=many.rsplit("\n", 1)[0]))
    assert not err and len(w.compiled[0][0].splitlines()) == 30


def test_one_test_runs_at_a_time():
    w = World()

    async def go(s):
        first = await _call(s, "run_test", steps=OPEN)
        second = await _call(s, "run_test", steps=OPEN)
        w.runs["run-1"].status = RunStatus.COMPLETED
        third = await _call(s, "run_test", steps=OPEN)
        return first, second, third
    first, second, third = _session(w, go)
    assert not first[0] and not third[0]
    assert second[0] and "already running" in second[1]
    assert [r[0] for r in w.started] == ["run-1", "run-2"]


def test_a_dashboard_run_in_the_users_own_browser_does_not_block_a_test():
    w = World()
    run = ExecutionRun("ext-1", "session", [], org_id=ORG)
    run.status = RunStatus.RUNNING  # headless is False: the extension drives the user's browser
    w.runs["ext-1"] = run
    err, _ = _session(w, lambda s: _call(s, "run_test", steps=OPEN))
    assert not err


def test_two_simultaneous_starts_start_one_test():
    w = World(compile_delay=0.2)

    async def go(s):
        return await asyncio.gather(_call(s, "run_test", steps=OPEN), _call(s, "run_test", steps=OPEN))
    results = _session(w, go)
    assert sorted(err for err, _ in results) == [False, True]
    assert len(w.started) == 1 and any("already running" in text for _, text in results)


def test_preparing_the_steps_too_long_is_refused_in_time(monkeypatch):
    monkeypatch.setattr(agent_runs, "COMPILE_TIMEOUT_S", 0.1)
    w = World(compile_delay=1.0)

    async def go(s):  # timed inside the session: asyncio.run later waits for the stray thread
        began = time.monotonic()
        return await _call(s, "run_test", steps=OPEN), time.monotonic() - began
    (err, text), took = _session(w, go)
    assert err and "took longer than" in text and w.started == []
    assert took < 0.9


def test_the_whole_start_keeps_within_30_seconds():
    # REQ-063 clause 3 as amended 2026-11-05: the budget covers the whole start, leaves room for the
    # transport, and preparing the steps and the handoff fit inside it.
    assert 0 < agent_runs.START_BUDGET_S <= 28
    assert 0 < agent_runs.COMPILE_TIMEOUT_S <= agent_runs.START_BUDGET_S
    assert 0 < agent_runs.HANDOFF_S < agent_runs.START_BUDGET_S


def _budget(monkeypatch, start=0.6, prepare=0.5, handoff=0.05):
    """The start's limits, scaled down from 28, 25 and 2 seconds."""
    monkeypatch.setattr(agent_runs, "START_BUDGET_S", start)
    monkeypatch.setattr(agent_runs, "COMPILE_TIMEOUT_S", prepare)
    monkeypatch.setattr(agent_runs, "HANDOFF_S", handoff)


def _slow_user(seconds):
    def user():  # as a slow database: blocks whichever thread runs it
        time.sleep(seconds)
        return ORG, "Bearer t"
    return user


async def _timed_run_test(s):  # timed inside the session: asyncio.run later waits for stray threads
    began = time.monotonic()
    return await _call(s, "run_test", steps=OPEN), time.monotonic() - began


def test_a_slow_user_lookup_and_preparation_together_are_refused_in_time(monkeypatch):
    # The lookup (0.3 s) and the preparation (0.4 s of its 0.5 s)
    # are each within limits, but together exceed the whole start's 0.6 s.
    _budget(monkeypatch)
    w = World(compile_delay=0.4)
    w.backend.user = _slow_user(0.3)
    (err, text), took = _session(w, _timed_run_test)
    assert err and "within 30 seconds" in text and took < 0.85
    assert len(w.compiled) == 1 and w.started == []  # the preparation ended later; nothing started from it


def test_a_user_lookup_slower_than_the_whole_start_is_refused_in_time(monkeypatch):
    _budget(monkeypatch)
    w = World()
    w.backend.user = _slow_user(0.9)
    (err, text), took = _session(w, _timed_run_test)
    assert err and "within 30 seconds" in text and took < 0.85
    assert w.compiled == [] and w.started == []  # the lookup ended later; nothing was prepared or started


def test_too_little_time_left_to_hand_the_test_over_is_refused(monkeypatch):
    _budget(monkeypatch, handoff=0.3)
    w = World(compile_delay=0.4)
    (err, text), took = _session(w, _timed_run_test)
    assert err and "within 30 seconds" in text and took < 0.6
    assert len(w.compiled) == 1 and w.started == []


def test_a_handoff_delayed_by_a_hanging_database_still_runs_its_test(monkeypatch):
    # If TestRobin's database hangs, an answer may come late; a test handed to the
    # browser runs, and a start is never refused and then run.
    _budget(monkeypatch)
    w = World()
    start = w.backend.start

    async def late_start(*args):
        time.sleep(0.7)  # as a hanging database inside start_run, which blocks the event loop
        return await start(*args)
    w.backend.start = late_start
    err, text = _session(w, lambda s: _call(s, "run_test", steps=OPEN))
    assert not err and "run-1" in text  # late, but the answer is the test's id
    assert not getattr(w.runs["run-1"], "abort_requested", False) and "run-1" in w.runner.started


def test_a_test_whose_browser_is_starting_is_pending_and_counts_as_running():
    w = World(register=False)

    async def go(s):
        first = await _call(s, "run_test", steps=OPEN)
        pending = await _call(s, "get_test_result", test_id="run-1")
        second = await _call(s, "run_test", steps=OPEN)
        w.evidence["run-1"].finalize()  # the browser did not start; the run was finalized
        failed = await _call(s, "get_test_result", test_id="run-1")
        third = await _call(s, "run_test", steps=OPEN)
        return first, pending, second, failed, third
    first, pending, second, failed, third = _session(w, go)
    assert not first[0] and not pending[0] and "pending" in pending[1]
    assert second[0] and "already running" in second[1]
    assert not failed[0] and "aborted before its first step" in failed[1]
    assert not third[0]


# --- One browser across every way in, and no start waits past its limit ---


def test_a_dashboard_test_whose_browser_is_starting_blocks_an_agent_test():
    # the dashboard's headless start holds the browser before its run appears in runs.
    w = World()
    w.dashboard.add("dash-1")

    async def go(s):
        refused = await _call(s, "run_test", steps=OPEN)
        w.dashboard.clear()  # its run is over
        return refused, await _call(s, "run_test", steps=OPEN)
    refused, later = _session(w, go)
    assert refused[0] and "already running" in refused[1]
    assert not later[0] and [r[0] for r in w.started] == ["run-1"]


def test_a_dashboard_test_started_while_the_steps_are_prepared_is_seen_before_starting():
    # the check is repeated after the (slow) preparation, right before the start.
    w = World(compile_delay=0.4)

    async def go(s):
        call = asyncio.create_task(_call(s, "run_test", steps=OPEN))
        await asyncio.sleep(0.15)
        w.dashboard.add("dash-1")  # the dashboard starts a headless test meanwhile
        return await call
    err, text = _session(w, go)
    assert err and "already running" in text
    assert len(w.compiled) == 1 and w.started == []  # prepared, but no second browser


def test_a_second_start_while_one_is_prepared_is_refused_at_once(monkeypatch):
    # no call waits for another's preparation, so each answers within its own limit.
    monkeypatch.setattr(agent_runs, "COMPILE_TIMEOUT_S", 0.3)
    w = World(compile_delay=0.6)

    async def timed(s, delay):
        await asyncio.sleep(delay)
        began = time.monotonic()
        err, text = await _call(s, "run_test", steps=OPEN)
        return err, text, time.monotonic() - began

    async def go(s):
        return await asyncio.gather(timed(s, 0), timed(s, 0.05))
    (err1, text1, took1), (err2, text2, took2) = _session(w, go)
    assert err1 and "took longer than" in text1 and took1 < 0.55
    assert err2 and "already running" in text2 and took2 < 0.15
    assert len(w.compiled) <= 1 and w.started == []


def test_a_real_driver_holds_the_browser_from_creation_until_stopped():
    from backend import headless_driver
    d = headless_driver.HeadlessDriver(run_id="reserve-check")
    assert d in headless_driver.RESERVED
    asyncio.run(d.stop())
    assert d not in headless_driver.RESERVED
    asyncio.run(d.stop())  # stopping twice stays a clean no-op
    assert d not in headless_driver.RESERVED


def test_the_app_counts_the_real_drivers():
    import inspect
    assert "reserved=lambda: bool(headless_driver.RESERVED)" in inspect.getsource(agent_runs.main_backend)


def test_the_result_while_running_and_once_finished():
    w = World()
    steps = f"{OPEN}\nClick 'More'\nCheck that the page says 'IANA'"

    async def go(s):
        await _call(s, "run_test", steps=steps)
        run = w.runs["run-1"]
        run.results.append(_step(1, StepStatus.PASSED, OPEN, summary="The page\n  loaded."))
        run.status_message = "Step 2/3: Click 'More'"
        running = await _call(s, "get_test_result", test_id="run-1")
        run.results.append(_step(2, StepStatus.FAILED, "Click 'More'", error="No 'More' link on the page"))
        run.status, run.status_message = RunStatus.ABORTED, "Stopped after a failed step"
        run.warnings = [{"type": "login_wall", "text": "Looks like a\nlogin wall."}]
        finished = await _call(s, "get_test_result", test_id="run-1")
        return running, finished
    running, finished = _session(w, go)
    assert not running[0] and not finished[0]
    assert running[1].splitlines()[0] == "Test run-1 (MCP test (3 steps)): running. Step 2/3: Click 'More'"
    assert f"1. passed: {OPEN} (The page loaded.)" in running[1]
    assert "/reports/" not in running[1]
    assert "Test run-1 (MCP test (3 steps)): aborted. Stopped after a failed step" in finished[1]
    assert "2. failed: Click 'More' (No 'More' link on the page)" in finished[1]
    assert "Warning: Looks like a login wall." in finished[1]
    assert finished[1].endswith("PDF evidence report: https://app.testrobin.ai/reports/run-1")
    assert "base64" not in running[1] + finished[1]


def test_an_unknown_id_or_another_organizations_test_is_not_found():
    w = World()
    other = ExecutionRun("run-x", "session", [], org_id="org-2")
    other.status = RunStatus.COMPLETED
    w.runs["run-x"] = other

    async def go(s):
        return await _call(s, "get_test_result", test_id="nope"), await _call(s, "get_test_result", test_id="run-x")
    for err, text in _session(w, go):
        assert err and "Not found" in text


# --- the address ---


class Inner:
    """Stands in for the rest of the app: records lifespan events and the requests it gets."""

    def __init__(self):
        self.events, self.paths = [], []

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                kind = message["type"].split(".")[1]
                self.events.append(kind)
                await send({"type": f"lifespan.{kind}.complete"})
                if kind == "shutdown":
                    return
        self.paths.append(scope["path"])
        await JSONResponse({"inner": scope["path"]})(scope, receive, send)


H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _rpc(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def _http(app, fn):
    """Run the app's lifespan around fn(client), as uvicorn does."""
    async def go():
        to_app, from_app = asyncio.Queue(), asyncio.Queue()
        life = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, to_app.get, from_app.put))
        await to_app.put({"type": "lifespan.startup"})
        assert (await from_app.get())["type"] == "lifespan.startup.complete"
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="https://app.testrobin.ai") as client:
                return await fn(client)
        finally:
            await to_app.put({"type": "lifespan.shutdown"})
            await from_app.get()
            await life
    return asyncio.run(go())


@pytest.fixture
def mounted():
    w, inner, emails = World(), Inner(), []
    app = mcp_server.mount(inner, lambda email: emails.append(email) or w.runner,
                           secret=SECRET, email=EMAIL)
    yield w, inner, app, emails
    access = logging.getLogger("uvicorn.access")
    for f in [f for f in access.filters if isinstance(f, mcp_server._RedactSecret)]:
        access.removeFilter(f)


def test_the_secret_address_answers_mcp_as_the_configured_user(mounted):
    w, inner, app, emails = mounted

    async def go(c):
        init = await c.post(f"/mcp/{SECRET}", headers=H, json=_rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}))
        tools = await c.post(f"/mcp/{SECRET}", headers=H, json=_rpc("tools/list"))
        call = await c.post(f"/mcp/{SECRET}", headers=H, json=_rpc("tools/call", {
            "name": "run_test", "arguments": {"steps": OPEN}}))
        return init, tools, call
    init, tools, call = _http(app, go)
    assert emails == [EMAIL]
    assert init.status_code == 200 and init.json()["result"]["serverInfo"]["name"] == "TestRobin"
    assert {t["name"] for t in tools.json()["result"]["tools"]} == {"run_test", "get_test_result"}
    assert call.json()["result"]["isError"] is False and "run-1" in call.json()["result"]["content"][0]["text"]
    assert inner.events == ["startup", "shutdown"] and inner.paths == []


def test_a_wrong_or_missing_secret_is_not_found_and_starts_nothing(mounted):
    w, inner, app, _ = mounted
    paths = (f"/mcp/{SECRET[:-1]}x", f"/mcp/{SECRET}x", f"/mcp/{SECRET}/", "/mcp", "/mcp/", f"/mcp/x/{SECRET}")

    async def go(c):
        out = []
        for p in paths:
            out.append(await c.post(p, headers=H, json=_rpc("tools/call", {"name": "run_test", "arguments": {"steps": OPEN}})))
            out.append(await c.get(p))
        return out
    for r in _http(app, go):
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    assert w.started == [] and w.compiled == [] and inner.paths == []


def test_every_other_request_reaches_the_app_unchanged(mounted):
    _, inner, app, _ = mounted

    async def go(c):
        return [(await c.get(p)).json() for p in ("/health", "/", "/mcpx", "/architecture/")]
    assert _http(app, go) == [{"inner": p} for p in ("/health", "/", "/mcpx", "/architecture/")]


def test_no_secret_means_no_mcp_address():
    inner, called = Inner(), []
    assert mcp_server.mount(inner, called.append, secret="", email=EMAIL) is inner
    assert called == []


@pytest.mark.parametrize("secret,email", [
    ("too-short", EMAIL),
    (SECRET[:31], EMAIL),
    (SECRET[:-1] + "/", EMAIL),
    (SECRET, ""),
])
def test_a_bad_secret_or_no_user_turns_mcp_off_loudly(secret, email):
    inner, called = Inner(), []
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    log = logging.getLogger("testrobin")
    log.addHandler(handler)
    try:
        assert mcp_server.mount(inner, called.append, secret=secret, email=email) is inner
    finally:
        log.removeHandler(handler)
    assert called == []
    assert any(r.levelno == logging.ERROR and "MCP is OFF" in r.getMessage() for r in records)


def test_the_secret_never_reaches_the_access_log(mounted):
    from uvicorn.logging import AccessFormatter
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
    access = logging.getLogger("uvicorn.access")
    access.addHandler(handler)
    level, access.level = access.level, logging.INFO
    try:
        access.info('%s - "%s %s HTTP/%s" %d', "203.0.113.5:4711", "POST", f"/mcp/{SECRET}", "1.1", 200)
    finally:
        access.removeHandler(handler)
        access.setLevel(level)
    line = stream.getvalue()
    assert SECRET not in line and '"POST /mcp/<secret> HTTP/1.1" 200' in line


# --- the deploy ---

_DEPLOY = (Path(__file__).resolve().parents[2] / "deploy" / "aws" / "deploy-fargate.sh").read_text(encoding="utf-8")
_MCP_START, _MCP_END = "# --- MCP and A2A settings (REQ-063, REQ-064) ---", "# --- end MCP and A2A settings ---"
_P = "arn:aws:ssm:us-east-2:123456789012:parameter/testrobin"
_PARAM = {"secret": "TESTROBIN_MCP_SECRET", "key": "TESTROBIN_A2A_KEY", "email": "TESTROBIN_MCP_USER_EMAIL"}


def agent_settings(*found, fail=False):
    """Run deploy-fargate.sh's own MCP and A2A block against a stand-in aws that finds `found`."""
    block = _DEPLOY[_DEPLOY.index(_MCP_START):_DEPLOY.index(_MCP_END)]
    fake = 'aws() { echo "CALL: $*" >&2; [ -z "$FAKE_FAIL" ] || return 254; printf "%s\\n" "$FAKE_FOUND"; }\n'
    prog = ('die() { echo "FATAL: $*" >&2; exit 1; }\nPROJECT=testrobin; REGION=us-east-2\n'
            f'P="{_P}"\n' + fake + block + '\nprintf "SECRETS<<%s>>" "$AGENT_SECRETS"\n')
    names = "\t".join(f"/testrobin/{_PARAM[f]}" for f in found)  # AWS lists them tab-separated
    env = dict(os.environ, FAKE_FOUND=names, FAKE_FAIL="1" if fail else "")
    return subprocess.run(["bash", "-c", prog], capture_output=True, text=True, env=env, check=False)


def task_settings(r):
    """The settings the block adds to the task definition's secrets list (after a stand-in first entry)."""
    added = r.stdout.split("SECRETS<<", 1)[1].rsplit(">>", 1)[0]
    return [d["name"] for d in json.loads('[{"name": "MOONSHOT_API_KEY", "valueFrom": "x"}' + added + "]")[1:]]


def test_the_deploy_leaves_mcp_off_when_ssm_has_no_secret():
    r = agent_settings()
    assert r.returncode == 0, r.stderr
    assert "MCP: off (no /testrobin/TESTROBIN_MCP_SECRET in SSM)" in r.stdout and task_settings(r) == []
    call = [line for line in r.stderr.splitlines() if line.startswith("CALL: ")]
    assert call == ["CALL: ssm get-parameters --names /testrobin/TESTROBIN_MCP_SECRET /testrobin/TESTROBIN_A2A_KEY "
                    "/testrobin/TESTROBIN_MCP_USER_EMAIL --region us-east-2 --query Parameters[].Name --output text"]


def test_the_deploy_gives_the_task_both_mcp_settings_from_ssm():
    r = agent_settings("email", "secret")  # in any order
    assert r.returncode == 0, r.stderr
    assert "MCP: on" in r.stdout and "A2A: off" in r.stdout
    assert task_settings(r) == ["TESTROBIN_MCP_SECRET", "TESTROBIN_MCP_USER_EMAIL"]
    assert f'{{"name": "TESTROBIN_MCP_SECRET", "valueFrom": "{_P}/TESTROBIN_MCP_SECRET"}}' in r.stdout
    # The MCP and A2A settings follow the secrets the app always gets (REQ-597 clause 2 builds that list).
    assert '"secrets": [${SECRETS_JSON}${CONTROL_JSON}${TLS_JSON}${AGENT_SECRETS}\n    ],' in _DEPLOY  # REQ-594 step 3a adds the controller's


def test_one_mcp_setting_without_the_other_stops_the_deploy():
    for found, fail, why in ((("secret",), False, "but not /testrobin/TESTROBIN_MCP_USER_EMAIL"),
                             (("email",), False, "but neither /testrobin/TESTROBIN_MCP_SECRET nor"),
                             ((), True, "could not read the MCP and A2A parameters from SSM")):
        r = agent_settings(*found, fail=fail)
        assert r.returncode == 1 and why in r.stderr, r.stdout + r.stderr
        assert "SECRETS<<" not in r.stdout


def test_the_deploy_never_reads_the_mcp_secret_itself():
    block = _DEPLOY[_DEPLOY.index(_MCP_START):_DEPLOY.index(_MCP_END)]
    assert "--with-decryption" not in block
    # the block runs after P is set and before the task definition is written
    assert _DEPLOY.index('P="arn:aws:ssm:') < _DEPLOY.index(_MCP_START) < _DEPLOY.index('cat > "$TASKDEF_JSON"')


# --- the architecture page ---

_PAGES = [Path(__file__).resolve().parents[2] / p / "index.html"
          for p in ("dashboard/architecture", "website/public/architecture")]


@pytest.mark.parametrize("page", _PAGES, ids=["architecture.testrobin.ai", "testrobin.ai-architecture"])
def test_the_architecture_page_explains_the_mcp_server_without_its_address(page):
    html = page.read_text(encoding="utf-8")
    section = html[html.index('<section class="pd-section" id="agents">'):]  # since REQ-064: MCP and A2A
    section = " ".join(section[:section.index("</section>")].split())  # as rendered: one space
    for phrase in ("Model Context Protocol (MCP)", "<code>run_test</code>", "<code>get_test_result</code>",
                   "plain English", "PDF", "one at a time", "private"):
        assert phrase in section
    assert "/mcp" not in html and "TESTROBIN_MCP" not in html and "9robots" not in html.lower()
    assert html.index('id="state"') < html.index('id="agents"') < html.index('id="implementation"')


def test_the_secret_reaches_no_server_log_line_even_at_debug_level(mounted):
    # The test's own HTTP client logs the address it calls; that is not the server.
    w, _, app, _ = mounted
    records = []
    handler = logging.Handler(level=logging.DEBUG)
    handler.emit = records.append
    root, level = logging.getLogger(), logging.getLogger().level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        async def go(c):
            for body in (_rpc("tools/list"), _rpc("tools/call", {"name": "run_test", "arguments": {"steps": OPEN}})):
                await c.post(f"/mcp/{SECRET}", headers=H, json=body)
        _http(app, go)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    server = [r for r in records if not r.name.startswith(("httpx", "httpcore"))]
    assert server and not any(SECRET in r.getMessage() for r in server)
    assert w.started  # the calls really ran
