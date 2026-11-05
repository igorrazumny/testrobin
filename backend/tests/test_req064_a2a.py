"""REQ-064: TestRobin's A2A agent (backend/a2a_server.py).

Tasks go through the official A2A SDK's own client, over HTTP, to mount() with a stand-in
for the rest of the app. The engine is the same stand-in REQ-063's tests use (`World`,
with the real ExecutionRun, StepResult and EvidenceRecord), so MCP and A2A can share one
Runner here as they do in backend/asgi.py.
"""
import asyncio
import logging
import time
import uuid

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.helpers.proto_helpers import get_artifact_text, new_text_part
from a2a.types import (AgentCard, CancelTaskRequest, GetTaskRequest, Message, Role,
                       SendMessageConfiguration, SendMessageRequest, TaskState)
from google.protobuf import json_format
from mcp.shared.memory import create_connected_server_and_client_session

from backend import a2a_server, agent_runs, mcp_server
from backend.orchestrator import ExecutionRun, RunStatus, StepStatus
from backend.tests.test_req063_mcp import EMAIL, OPEN, ORG, Inner, World, _http, _step

KEY = "Rk3_wQ9-zT1yVb6nLp0sXc8mHd2eFg4uJa5o"  # 36 URL-safe characters, made up
BASE = "https://app.testrobin.ai"
STATE = TaskState.Name


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(a2a_server, "POLL_S", 0.02)


def _mount(world, inner=None, key=KEY, email=EMAIL):
    return a2a_server.mount(inner or Inner(), lambda e: world.runner, key=key, email=email, version="test")


async def _client(http):
    card = json_format.ParseDict((await http.get("/.well-known/agent-card.json")).json(), AgentCard())
    return await create_client(card, ClientConfig(httpx_client=http, streaming=False))


def _message(text):
    return Message(role=Role.ROLE_USER, message_id=str(uuid.uuid4()), parts=[new_text_part(text)])


async def _send(client, text):
    request = SendMessageRequest(message=_message(text),
                                 configuration=SendMessageConfiguration(return_immediately=True))
    async for response in client.send_message(request):
        if response.HasField("task"):
            return response.task
    raise AssertionError("no task came back")


async def _until(client, task_id, done=("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED")):
    for _ in range(300):
        task = await client.get_task(GetTaskRequest(id=task_id))
        if STATE(task.status.state) in done:
            return task
        await asyncio.sleep(0.02)
    raise AssertionError(f"task stayed {STATE(task.status.state)}")


def _with_client(app, fn, key=KEY):
    async def go(http):
        http.headers["Authorization"] = f"Bearer {key}"
        return await fn(await _client(http))
    return _http(app, go)


def _status_text(task):
    return " ".join(p.text for p in task.status.message.parts)


# --- the card ---


def test_the_agent_card_is_public_parses_with_the_sdk_and_holds_no_key():
    async def go(http):
        return await http.get("/.well-known/agent-card.json")
    r = _http(_mount(World()), go)
    assert r.status_code == 200 and KEY not in r.text
    card = json_format.ParseDict(r.json(), AgentCard())
    assert card.name == "TestRobin" and card.version == "test"
    (iface,) = card.supported_interfaces
    assert (iface.url, iface.protocol_binding, iface.protocol_version) == (f"{BASE}/a2a", "JSONRPC", "1.0")
    assert card.security_schemes["bearer"].http_auth_security_scheme.scheme == "Bearer"
    assert list(card.security_requirements[0].schemes) == ["bearer"]
    (skill,) = card.skills
    assert skill.id == "run-ui-test" and "plain English" in skill.description and "at most 30" in skill.description
    assert not card.capabilities.streaming and not card.capabilities.push_notifications


# --- tasks ---


def test_a_task_runs_the_test_and_completes_with_the_result():
    w = World()

    async def go(client):
        task = await _send(client, f"{OPEN}\nClick 'More'")
        first = (STATE(task.status.state), _status_text(task))
        run = w.runs["run-1"]
        run.results.append(_step(1, StepStatus.PASSED, OPEN, summary="The page loaded."))
        run.results.append(_step(2, StepStatus.FAILED, "Click 'More'", error="No 'More' link"))
        run.status = RunStatus.COMPLETED
        return first, await _until(client, task.id)
    (state, said), done = _with_client(_mount(w), go)
    assert state == "TASK_STATE_WORKING" and "Started TestRobin test run-1 (2 steps)" in said
    assert w.started[0][2:] == ("A2A test (2 steps)", f"{OPEN}\nClick 'More'", "Bearer t", "a2a")
    assert STATE(done.status.state) == "TASK_STATE_COMPLETED"  # completed whatever the verdict
    (artifact,) = done.artifacts
    text = get_artifact_text(artifact)
    assert f"1. passed: {OPEN} (The page loaded.)" in text and "2. failed: Click 'More' (No 'More' link)" in text
    assert text.endswith(f"PDF evidence report: {BASE}/reports/run-1") and "base64" not in text
    assert artifact.metadata["testrobin_run_id"] == "run-1"
    # The test's own status and step counts, for a client to decide without parsing the text.
    meta = json_format.MessageToDict(artifact.metadata)
    assert (meta["testrobin_status"], meta["steps_total"], meta["steps_passed"]) == ("completed", 2, 1)


@pytest.mark.parametrize("text,why", [("", "no steps"), ("  \n ", "no steps"),
                                      ("\n".join(f"Click 'B{i}'" for i in range(31)), "31 steps")])
def test_no_steps_or_more_than_30_are_rejected_and_nothing_starts(text, why):
    w = World()
    task = _with_client(_mount(w), lambda client: _send(client, text))
    assert STATE(task.status.state) == "TASK_STATE_REJECTED" and why in _status_text(task)
    assert w.compiled == [] and w.started == []


def test_the_callers_lookup_counts_against_a_starts_30_seconds(monkeypatch):
    # A2A looks the caller up (OrgContext, synchronously) before
    # the task reaches the runner, and that time counts too. Two 0.25 s lookups and 0.2 s of
    # preparation exceed the whole start's 0.6 s, although each is within its own limit.
    monkeypatch.setattr(agent_runs, "START_BUDGET_S", 0.6)
    monkeypatch.setattr(agent_runs, "COMPILE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(agent_runs, "HANDOFF_S", 0.05)
    w = World(compile_delay=0.2)

    def slow_user():
        time.sleep(0.25)
        return ORG, "Bearer t"
    w.backend.user = slow_user
    task = _with_client(_mount(w), lambda client: _send(client, OPEN))
    assert STATE(task.status.state) == "TASK_STATE_REJECTED" and "within 30 seconds" in _status_text(task)
    assert w.started == []  # and nothing started later, once the preparation ended


def test_one_test_at_a_time_across_mcp_and_a2a():
    w = World()  # one Runner behind both ways in, as in backend/asgi.py

    async def go(client):
        a2a_task = await _send(client, OPEN)
        async with create_connected_server_and_client_session(mcp_server.build(w.runner)) as mcp:
            mcp_while_a2a = await mcp.call_tool("run_test", {"steps": OPEN})
            w.runs["run-1"].status = RunStatus.COMPLETED
            await _until(client, a2a_task.id)
            mcp_after = await mcp.call_tool("run_test", {"steps": OPEN})
            a2a_while_mcp = await _send(client, OPEN)
        return mcp_while_a2a, mcp_after, a2a_while_mcp
    mcp_while_a2a, mcp_after, a2a_while_mcp = _with_client(_mount(w), go)
    assert mcp_while_a2a.isError and "already running" in mcp_while_a2a.content[0].text
    assert not mcp_after.isError and [r[5] for r in w.started] == ["a2a", "mcp"]
    assert STATE(a2a_while_mcp.status.state) == "TASK_STATE_REJECTED" and "already running" in _status_text(a2a_while_mcp)


def test_a_test_that_could_not_run_fails_the_task():
    w = World(register=False)  # the run never appears: its browser did not start

    async def go(client):
        task = await _send(client, OPEN)
        w.evidence["run-1"].finalize()
        return await _until(client, task.id)
    done = _with_client(_mount(w), go)
    assert STATE(done.status.state) == "TASK_STATE_FAILED"
    assert "did not start" in get_artifact_text(done.artifacts[0])


def test_a_crashed_run_fails_the_task():
    w = World()

    async def go(client):
        task = await _send(client, OPEN)
        w.runs["run-1"].status = RunStatus.FAILED
        return await _until(client, task.id)
    assert STATE(_with_client(_mount(w), go).status.state) == "TASK_STATE_FAILED"


def test_cancelling_a_running_task_stops_the_test():
    w = World()

    async def go(client):
        task = await _send(client, OPEN)
        canceled = await client.cancel_task(CancelTaskRequest(id=task.id))
        return canceled, await client.get_task(GetTaskRequest(id=task.id))
    canceled, later = _with_client(_mount(w), go)
    assert STATE(later.status.state) == "TASK_STATE_CANCELED"
    assert w.runs["run-1"].abort_requested is True


def test_cancelling_while_the_browser_starts_stops_the_run_once_it_runs(monkeypatch):
    w = World(register=False)

    async def go(client):
        task = await _send(client, OPEN)
        await client.cancel_task(CancelTaskRequest(id=task.id))
        run = ExecutionRun("run-1", "agent-x", [], org_id=ORG)  # the browser is up; the run begins
        run.headless, run.status, run.abort_requested = True, RunStatus.RUNNING, False
        w.runs["run-1"] = run
        for _ in range(40):
            if run.abort_requested:
                break
            await asyncio.sleep(0.05)
        return run.abort_requested
    assert _with_client(_mount(w), go) is True


def test_an_unknown_task_is_not_found():
    async def go(client):
        with pytest.raises(Exception) as caught:
            await client.get_task(GetTaskRequest(id="nope"))
        return str(caught.value)
    assert "not found" in _with_client(_mount(World()), go).lower()


# --- Tasks stay with their organization; the task comes back at once ---


async def _not_found(call):
    with pytest.raises(Exception) as caught:
        await call
    return "not found" in str(caught.value).lower()


def test_another_organization_can_neither_read_nor_continue_a_task():
    # the configured user moves to another organization after the task ran.
    w = World()

    async def go(client):
        task = await _send(client, OPEN)
        w.runs["run-1"].status = RunStatus.COMPLETED
        await _until(client, task.id)
        w.backend.user = lambda: ("org-2", "Bearer t")
        read = await _not_found(client.get_task(GetTaskRequest(id=task.id)))
        more = Message(role=Role.ROLE_USER, message_id=str(uuid.uuid4()), task_id=task.id, parts=[new_text_part(OPEN)])
        continued = await _not_found(_first(client, SendMessageRequest(message=more)))
        w.backend.user = lambda: (ORG, "Bearer t")
        again = await client.get_task(GetTaskRequest(id=task.id))
        return read, continued, again
    read, continued, again = _with_client(_mount(w), go)
    assert read and continued
    assert STATE(again.status.state) == "TASK_STATE_COMPLETED"  # its own organization still reads it
    assert len(w.started) == 1


def test_another_organization_cannot_cancel_a_running_task():
    w = World()

    async def go(client):
        task = await _send(client, OPEN)
        w.backend.user = lambda: ("org-2", "Bearer t")
        refused = await _not_found(client.cancel_task(CancelTaskRequest(id=task.id)))
        stopped_by_other = w.runs["run-1"].abort_requested
        w.backend.user = lambda: (ORG, "Bearer t")
        await client.cancel_task(CancelTaskRequest(id=task.id))
        return refused, stopped_by_other, await client.get_task(GetTaskRequest(id=task.id))
    refused, stopped_by_other, later = _with_client(_mount(w), go)
    assert refused and stopped_by_other is False
    assert STATE(later.status.state) == "TASK_STATE_CANCELED" and w.runs["run-1"].abort_requested is True


async def _first(client, request):
    async for response in client.send_message(request):
        if response.HasField("task"):
            return response.task
    raise AssertionError("no task came back")


def test_a_default_request_gets_the_task_at_once():
    # the SDK's default asks to wait for the result; TestRobin still answers with the task.
    # Timed, not bounded with wait_for: a waiting request that is cancelled (or times out) hands
    # back the still-working task, so only the time to the first answer tells the two apart.
    w = World()

    async def go(client):
        began = time.monotonic()
        task = await asyncio.wait_for(_first(client, SendMessageRequest(message=_message(OPEN))), 3)
        took = time.monotonic() - began
        first = STATE(task.status.state)
        still_running = w.runs["run-1"].status == RunStatus.RUNNING
        w.runs["run-1"].status = RunStatus.COMPLETED
        return first, still_running, took, await _until(client, task.id)
    first, still_running, took, done = _with_client(_mount(w), go)
    assert first == "TASK_STATE_WORKING" and still_running and took < 0.5, took
    assert STATE(done.status.state) == "TASK_STATE_COMPLETED"


# --- access ---


@pytest.mark.parametrize("header", [None, "Bearer wrong", f"Bearer {KEY}x", f"Basic {KEY}", KEY, f"Bearer{KEY}"])
def test_a_wrong_or_missing_key_is_refused_and_starts_nothing(header):
    w = World()

    async def go(http):
        headers = {"Content-Type": "application/json"} | ({"Authorization": header} if header else {})
        body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {
            "role": "ROLE_USER", "messageId": "m1", "parts": [{"text": OPEN}]}}}
        return await http.post("/a2a", headers=headers, json=body)
    r = _http(_mount(w), go)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert w.compiled == [] and w.started == []


def test_the_bearer_scheme_is_case_insensitive():
    async def go(http):  # the key is accepted, so the answer is the protocol's own "not found"
        return await http.post("/a2a", headers={"Authorization": f"bearer {KEY}", "A2A-Version": "1.0"},
                               json={"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "nope"}})
    r = _http(_mount(World()), go)
    assert r.status_code == 200 and "error" in r.json() and "not found" in r.text.lower()


def test_no_key_means_no_card_and_no_a2a_address():
    inner, called, records = Inner(), [], []
    handler = logging.Handler()
    handler.emit = records.append
    log = logging.getLogger("testrobin")
    log.addHandler(handler)
    try:
        assert a2a_server.mount(inner, called.append, key="", email=EMAIL) is inner
    finally:
        log.removeHandler(handler)
    assert called == [] and records == []  # an ordinary setup: off, and quiet about it


@pytest.mark.parametrize("key,email", [("too-short", EMAIL), (KEY[:31], EMAIL), (KEY[:-1] + "/", EMAIL), (KEY, "")])
def test_a_bad_key_or_no_user_turns_a2a_off_loudly(key, email):
    inner, called, records = Inner(), [], []
    handler = logging.Handler()
    handler.emit = records.append
    log = logging.getLogger("testrobin")
    log.addHandler(handler)
    try:
        assert a2a_server.mount(inner, called.append, key=key, email=email) is inner
    finally:
        log.removeHandler(handler)
    assert called == [] and any(r.levelno == logging.ERROR and "A2A is OFF" in r.getMessage() for r in records)


def test_every_other_request_reaches_the_app_unchanged():
    inner = Inner()

    async def go(http):
        return [(await http.get(p)).json() for p in ("/health", "/", "/a2ax", "/.well-known/other.json")]
    assert _http(_mount(World(), inner), go) == [{"inner": p} for p in ("/health", "/", "/a2ax", "/.well-known/other.json")]


def test_the_key_never_reaches_the_logs():
    w, records = World(), []
    handler = logging.Handler(level=logging.DEBUG)
    handler.emit = records.append
    root, level = logging.getLogger(), logging.getLogger().level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        async def go(client):
            task = await _send(client, OPEN)
            w.runs["run-1"].status = RunStatus.COMPLETED
            return await _until(client, task.id)
        _with_client(_mount(w), go)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    assert records and not any(KEY in r.getMessage() for r in records)


# --- the deploy ---

from backend.tests.test_req063_mcp import agent_settings, task_settings  # noqa: E402


def test_the_deploy_gives_the_task_the_a2a_key_with_the_user():
    r = agent_settings("key", "email")
    assert r.returncode == 0, r.stderr
    assert "A2A: on (key /testrobin/TESTROBIN_A2A_KEY)" in r.stdout and "MCP: off" in r.stdout
    assert task_settings(r) == ["TESTROBIN_A2A_KEY", "TESTROBIN_MCP_USER_EMAIL"]
    both = agent_settings("email", "key", "secret")
    assert both.returncode == 0 and "MCP: on" in both.stdout and "A2A: on" in both.stdout
    assert task_settings(both) == ["TESTROBIN_MCP_SECRET", "TESTROBIN_A2A_KEY", "TESTROBIN_MCP_USER_EMAIL"]


def test_the_a2a_key_without_the_user_stops_the_deploy():
    r = agent_settings("key")
    assert r.returncode == 1 and "but not /testrobin/TESTROBIN_MCP_USER_EMAIL" in r.stderr
    assert "SECRETS<<" not in r.stdout


# --- the release agent ---

import importlib.util  # noqa: E402
import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("a2a_release_agent", _ROOT / "scripts" / "a2a_release_agent.py")
release_agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_agent)


def _release(world, finish):
    """Run the release agent in-process against mount(); `finish(run)` plays TestRobin's part."""
    app, said = _mount(world), []

    async def go():
        async def testrobin():
            while "run-1" not in world.runs:
                await asyncio.sleep(0.01)
            finish(world.runs["run-1"])
        helper = asyncio.create_task(testrobin())
        code = await release_agent.run(BASE, release_agent.DEMO_TEST, KEY, timeout_s=10, poll_s=0.02,
                                       transport=httpx.ASGITransport(app=app), out=said.append)
        await helper
        return code
    return asyncio.run(go()), said


def _finish(*verdicts):
    def finish(run):
        for n, v in enumerate(verdicts, 1):
            run.results.append(_step(n, StepStatus.PASSED if v else StepStatus.FAILED, f"step {n}",
                                     summary="done" if v else "", error=None if v else "not there"))
        run.status = RunStatus.COMPLETED
    return finish


def test_the_release_agent_finds_testrobin_hands_it_a_test_and_follows_it():
    w = World()
    code, said = _release(w, _finish(True, True, True, True, True))
    assert code == 0
    assert said[0] == f"Found TestRobin at {BASE}/a2a (A2A 1.0): Run a UI test"
    assert said[1].startswith("Task ") and "TASK_STATE_WORKING: Started TestRobin test run-1 (5 steps)" in said[1]
    assert "5. passed: step 5 (done)" in "\n".join(said) and f"{BASE}/reports/run-1" in "\n".join(said)
    assert said[-1] == "Release check: PASSED (TASK_STATE_COMPLETED, test completed, 5 of 5 steps passed)"
    assert w.started[0][3] == release_agent.DEMO_TEST and w.started[0][5] == "a2a"


def test_the_release_agent_exits_1_when_a_step_fails():
    code, said = _release(World(), _finish(True, False))
    assert code == 1
    assert said[-1] == "Release check: NOT PASSED (TASK_STATE_COMPLETED, test completed, 1 of 5 steps passed)"


def test_the_release_agent_does_not_pass_an_aborted_incomplete_test():
    # The task completes whatever the verdict, and the absent steps count.
    def aborted(run):
        run.results.append(_step(1, StepStatus.PASSED, "step 1", summary="done"))
        run.status = RunStatus.ABORTED
    code, said = _release(World(), aborted)
    assert code == 1
    assert said[-1] == "Release check: NOT PASSED (TASK_STATE_COMPLETED, test aborted, 1 of 5 steps passed)"


def test_the_release_agent_does_not_pass_a_stopped_test_even_with_every_step_passed():
    def stopped(run):
        _finish(True, True, True, True, True)(run)
        run.status = RunStatus.ABORTED
    code, said = _release(World(), stopped)
    assert code == 1
    assert said[-1] == "Release check: NOT PASSED (TASK_STATE_COMPLETED, test aborted, 5 of 5 steps passed)"


def test_the_release_agent_does_not_pass_a_test_with_fewer_steps_than_it_sent():
    class Short(World):
        def compile(self, text, title, authorization):  # a compiler that dropped the last line
            return super().compile("\n".join(text.splitlines()[:-1]), title, authorization)
    code, said = _release(Short(), _finish(True, True, True, True))
    assert code == 1
    assert said[-1] == ("Release check: NOT PASSED (TASK_STATE_COMPLETED, test completed, "
                        "4 of 4 steps passed, 5 requested)")


def test_the_release_agent_needs_the_key(monkeypatch, capsys):
    monkeypatch.delenv("TESTROBIN_A2A_KEY", raising=False)
    assert release_agent.main([]) == 2 and "TESTROBIN_A2A_KEY is not set" in capsys.readouterr().err


def test_make_a2a_release_check_reads_the_key_from_ssm_into_the_environment():
    mk = (_ROOT / "Makefile").read_text(encoding="utf-8")
    block = mk[mk.index("\na2a-release-check:"):]
    block = block[:block.index("\n\n")]
    assert 'TESTROBIN_A2A_KEY="$$(aws ssm get-parameter --name /testrobin/TESTROBIN_A2A_KEY --with-decryption' in block
    r = subprocess.run(["make", "-n", "a2a-release-check", "ARGS=--steps t.txt"], cwd=_ROOT,
                       capture_output=True, text=True, check=False)  # -n prints, runs nothing
    assert r.returncode == 0 and r.stdout.strip().endswith(".venv/bin/python scripts/a2a_release_agent.py --steps t.txt")


def test_the_release_agent_exits_1_when_the_run_crashes_after_passing_steps():
    def crash(run):
        run.results.append(_step(1, StepStatus.PASSED, "step 1", summary="done"))
        run.status = RunStatus.FAILED
    code, said = _release(World(), crash)
    assert code == 1 and said[-1] == "Release check: NOT PASSED (TASK_STATE_FAILED, test failed, 1 of 5 steps passed)"


# --- the architecture page ---

_PAGES = [_ROOT / p / "index.html" for p in ("dashboard/architecture", "website/public/architecture")]


@pytest.mark.parametrize("page", _PAGES, ids=["architecture.testrobin.ai", "testrobin.ai-architecture"])
def test_the_architecture_page_explains_both_ways_in_and_their_security(page):
    html = page.read_text(encoding="utf-8")
    section = html[html.index('<section class="pd-section" id="agents">'):]
    section = " ".join(section[:section.index("</section>")].split())  # as rendered: one space
    assert "<h2>AI agents: MCP and A2A</h2>" in section
    for phrase in ("Model Context Protocol (MCP)", "A2A (Agent2Agent)", "agent card", "ends completed",
                   "failed, if the test could not run", "canceled by the caller", "release agent",
                   "<strong>Security.</strong>", "private MCP address or of its A2A key", "start, follow and cancel tests",
                   "public pages", "one at a time", "no access to TestRobin&rsquo;s other data", "Prompt injection",
                   "untrusted input", "nobody&rsquo;s login session", "treat the results as data",
                   "Where data goes", "vision model"):
        assert phrase in section, phrase
    for leak in ("/a2a", "/mcp", "TESTROBIN_", "9robots", "Bearer"):
        assert leak not in html, leak


@pytest.mark.parametrize("page", _PAGES, ids=["architecture.testrobin.ai", "testrobin.ai-architecture"])
def test_the_architecture_page_draws_both_ways_in_and_an_a2a_task(page):
    # Clause 8 as amended 2026-11-04: a hero card, both diagrams, a comparison and a sequence.
    html = page.read_text(encoding="utf-8")
    assert '<a href="#agents" class="pd-card pd-card--wide" data-target="agents">' in html
    at = html.index("arch-diagram--overview")
    overview = html[at:html.index("</svg>", at)]
    for label in (">AI assistant<", ">e.g. Claude · MCP: tools<", ">Other agents<", ">A2A: tasks<"):
        assert label in overview, label
    assert overview.count(">gets text + PDF<") == 2, "both agent entries get text and the same PDF back"
    at = html.index("arch-diagram--detail")
    detail = html[at:html.index("</section>", at)]
    for label in (">AI assistant (e.g. Claude)<", ">MCP: tools<", ">Other agents<", ">A2A: tasks<",
                  ">MCP server<", "Streamable HTTP<br>tools run_test, get_test_result<br>private address",
                  ">A2A agent<", "public agent card<br>tasks over JSON-RPC (A2A 1.0)<br>key required",
                  ">Agent runner<", ">one test at a time<", ">drives<", ">Step results as text<", ">to the caller<"):
        assert label in detail, label
    assert detail.index(">AI agents<") < detail.index("AWS edge <span"), "agents come in through the edge"
    section = html[html.index('<section class="pd-section" id="agents">'):]
    section = " ".join(section[:section.index("</section>")].split())  # as rendered: one space
    compare = section[section.index('<div class="agents-compare">'):section.index('<p class="seq-label">')]
    for phrase in ("<h4>MCP</h4>", "For AI assistants", "TestRobin is a tool", "The caller stays in charge",
                   "Start the test, then read its result", "<h4>A2A</h4>", "For other agents", "TestRobin is an agent",
                   "It takes the whole test as a task and works on it on its own",
                   "It is found through its agent card", "The task is working, then completed, failed or canceled"):
        assert phrase in compare, phrase
    sequence = section[section.index('<div class="arch-sequence">'):section.index("<strong>Security.</strong>")]
    assert 'role="img" aria-label="Sequence of an A2A task:' in sequence
    drawn = sequence[sequence.index("<rect", sequence.index('aria-label="Sequence')):]  # past the accessible name
    steps = ("reads the agent card", "sends the test", "task: working", "TestRobin runs it in its browser",
             "asks for the task", "task: completed", "with the step results and the PDF report")
    assert [drawn.index(s) for s in steps] == sorted(drawn.index(s) for s in steps), "the steps in order"
    assert "planned" not in (overview + detail + section).lower()
