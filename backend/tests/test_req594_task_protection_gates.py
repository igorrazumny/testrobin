"""REQ-594 phase 2, step 3c: the protection's gates in front of the starts (backend/task_protection.py, the HTTP
starts; backend/agent_runs.py, the agents' starts) and the work hooks, on and off.

Against the stand-in in backend/tests/protection_stand_in.py. Plan: the step 3c plan,
revision 3.
"""
import asyncio
import time

import pytest

from backend import agent_runs, control, task_protection as tp
from backend.tests.protection_stand_in import ENABLE, OFF, agent, on, run, slow  # noqa: F401


def login():
    from backend.auth_local import create_access_token
    return [(b"authorization", ("Bearer " + create_access_token("u-1", "o-1", "a@b.c", "admin")).encode())]


def call(app, method, path, headers=()):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": "http", "method": method, "path": path, "headers": list(headers)}, receive, send))
    return sent


def inner_app():
    calls = []

    async def app(scope, receive, send):
        calls.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})
    return app, calls


@pytest.fixture
def observing(agent, monkeypatch):
    monkeypatch.setenv("TASK_PROTECTION", "observe")
    monkeypatch.setenv("ECS_AGENT_URI", agent.base)
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", agent.metadata)
    monkeypatch.setattr(tp, "_mode", None)
    monkeypatch.setattr(tp, "_manager", None)
    monkeypatch.setattr(tp.Manager, "_start_loop", lambda self: None)
    return agent


def test_off_nothing_is_there(monkeypatch):
    monkeypatch.delenv("TASK_PROTECTION", raising=False)
    monkeypatch.setattr(tp, "_mode", None)
    monkeypatch.setattr(tp, "_manager", None)
    inner, _ = inner_app()
    assert tp.mount(inner) is inner and tp.state() == {"mode": "off"} and asyncio.run(tp.gate()) is True
    tp.changed()                                  # no manager: nothing happens


def test_off_an_agents_start_and_every_work_hook_call_nothing(agent, monkeypatch):
    """The production setting in 3c: TASK_PROTECTION unset. No start or lifecycle hook reaches the agent or the
    metadata endpoint, even with their addresses present."""
    from backend import execution_slots, headless_driver
    monkeypatch.delenv("TASK_PROTECTION", raising=False)
    monkeypatch.setenv("ECS_AGENT_URI", agent.base)
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", agent.metadata)
    monkeypatch.setattr(tp, "_mode", None)
    monkeypatch.setattr(tp, "_manager", None)
    runner, started = a_runner()

    async def scenario():
        assert await runner.start("Open the page", "t", "mcp") == ("run-1", 1)   # the slot, the gate, the handoff
        with execution_slots.reservation():                                    # a folder's slot
            await asyncio.sleep(0)

        async def short():
            await asyncio.sleep(0)
        await execution_slots.spawn(short())                                    # a run task, started and finished
        driver = headless_driver.HeadlessDriver("r-1")                          # the browser reserved and freed
        await driver.stop()
        return control.quiescence({"run_tasks": 0})["protection"]

    assert run(scenario()) == {"mode": "off"} and started
    assert agent.seen == [] and agent.metadata_reads == 0


def test_only_the_four_http_starts_with_a_login_pass_the_gate_once(observing):
    agent = observing
    inner, calls = inner_app()
    app = tp.mount(inner)
    tp._manager.work = lambda: {"run_tasks": 1}   # work counted, so nothing clears between the requests
    for method, path, headers in (("POST", "/runs/start", ()), ("POST", "/runs/start", [(b"authorization", b"Bearer x")]),
                                  ("GET", "/runs/start", login()), ("POST", "/runs/r-1/stop", login()),
                                  ("POST", "/folders/f-1/runs", login()), ("POST", "/test-cases/compile-text", login())):
        assert call(app, method, path, headers)[0]["status"] == 200
    assert agent.seen == []                       # no login, another method or path, a standalone compile: no call
    agent.answer(on())
    for path in ("/runs/start", "/runs/start-batch", "/runs/parallel", "/folders/f-1/run"):
        assert call(app, "POST", path, login())[0]["status"] == 200
    assert calls[-4:] == ["/runs/start", "/runs/start-batch", "/runs/parallel", "/folders/f-1/run"]
    assert agent.puts() == [ENABLE]               # one grant covers the starts after it
    assert control.quiescence({"run_tasks": 0})["protection"]["protected"] is True


def test_through_the_gate_an_unconfirmed_start_still_reaches_its_route(observing):
    agent = observing
    inner, calls = inner_app()
    app = tp.mount(inner)
    tp._manager.work = lambda: {"run_tasks": 1}
    agent.answer((400, {"error": {"Code": "AccessDeniedException"}}, 0))
    assert call(app, "POST", "/runs/start", login())[0]["status"] == 200
    assert calls == ["/runs/start"] and tp.state()["unconfirmed_starts"] == 1


def test_with_the_gate_two_concurrent_headless_starts_still_let_only_one_through(observing):
    agent = observing
    busy, ran = {"now": False}, []

    async def route(scope, receive, send):        # checks busy and spawns with nothing awaited between (REQ-606)
        status = 409 if busy["now"] else 200
        if status == 200:
            busy["now"] = True
            ran.append(scope["path"])
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    app = tp.mount(route)
    tp._manager.work = lambda: {"run_tasks": 1}
    agent.answer(slow(on(), 0.3))
    statuses = []

    async def both():
        async def one():
            sent = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            await app({"type": "http", "method": "POST", "path": "/runs/start", "headers": login()}, receive, send)
            statuses.append(sent[0]["status"])
        await asyncio.gather(one(), one())

    asyncio.run(both())
    assert sorted(statuses) == [200, 409] and len(ran) == 1 and agent.puts() == [ENABLE]


def a_runner(compile_seconds=0.0):
    started = []

    def compile_steps(text, title, authorization):
        time.sleep(compile_seconds)
        return [{"step_number": 1}]

    async def start(steps, title, text, authorization, source):
        started.append(time.monotonic())
        return "run-1"

    backend = agent_runs.Backend(user=lambda: ("o-1", "Bearer x"), compile=compile_steps, start=start,
                                 runs={}, evidence={}, reserved=lambda: False)
    return agent_runs.Runner(backend), started


def agents_manager(agent, monkeypatch, timeout=3.0):
    m = tp.Manager(tp.Agent(agent.base, agent.metadata, timeout=timeout), control.work)
    m._start_loop = lambda: None
    monkeypatch.setattr(tp, "_mode", "observe")
    monkeypatch.setattr(tp, "_manager", m)
    return m


def test_an_agents_enable_overlaps_the_preparation(agent, monkeypatch):
    m = agents_manager(agent, monkeypatch)
    agent.answer(slow(on(), 1.0), OFF)
    runner, started = a_runner(compile_seconds=1.0)

    async def scenario():
        began = time.monotonic()
        assert await runner.start("Open the page", "t", "mcp") == ("run-1", 1)
        return time.monotonic() - began

    took = run(scenario())
    assert started and 0.9 < took < 1.7           # the enable ran while the steps were prepared, not after
    assert agent.puts()[0] == ENABLE and m.state()["unconfirmed_starts"] == 0


def test_a_silent_agent_never_makes_an_agents_test_too_slow(agent, monkeypatch):
    """The gate stops a margin before the handoff's limit, so a start whose
    preparation left time starts, unconfirmed and counted, however long the agent stays silent."""
    m = agents_manager(agent, monkeypatch, timeout=5.0)
    monkeypatch.setattr(agent_runs, "START_BUDGET_S", 4.0)
    monkeypatch.setattr(agent_runs, "HANDOFF_S", 0.5)
    monkeypatch.setattr(agent_runs, "GATE_MARGIN_S", 0.5)
    agent.answer(slow(on(), 6.0))                 # the agent accepts the connection and does not answer
    runner, started = a_runner(compile_seconds=1.0)

    async def scenario():
        began = time.monotonic()
        assert await runner.start("Open the page", "t", "mcp") == ("run-1", 1)
        return time.monotonic() - began

    took = run(scenario())
    assert started and took < 3.6 and m.state()["unconfirmed_starts"] == 1


def test_an_agents_start_whose_preparation_used_the_time_is_refused_before_any_run(agent, monkeypatch):
    agents_manager(agent, monkeypatch)
    monkeypatch.setattr(agent_runs, "START_BUDGET_S", 4.0)
    monkeypatch.setattr(agent_runs, "HANDOFF_S", 0.5)
    agent.answer(on(), OFF)
    runner, started = a_runner(compile_seconds=3.7)

    async def scenario():
        with pytest.raises(agent_runs.Refused) as refused:
            await runner.start("Open the page", "t", "mcp")
        return str(refused.value)

    assert run(scenario()) == agent_runs.TOO_SLOW and started == []   # as today


def test_an_agents_start_under_a_standing_grant_does_not_wait_for_a_renewal(agent, monkeypatch):
    m = agents_manager(agent, monkeypatch)
    m.valid_until = time.monotonic() + 25 * 60   # a confirmed grant with 25 minutes left: renewal due
    agent.answer(slow(on(), 2.0), OFF)
    runner, started = a_runner()

    async def scenario():
        began = time.monotonic()
        assert await runner.start("Open the page", "t", "mcp") == ("run-1", 1)
        return time.monotonic() - began

    assert run(scenario()) < 0.5 and started


def test_a_failing_notification_never_wedges_a_slot_a_run_task_or_the_browser(monkeypatch):
    from backend import execution_slots, headless_driver

    class Broken:
        def changed(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(tp, "_manager", Broken())

    async def scenario():
        lease = execution_slots.acquire()        # the notification raises right after the slot is taken
        assert execution_slots.held()
        execution_slots.release(lease)
        assert not execution_slots.held()

        async def short():
            await asyncio.sleep(0)
        await execution_slots.spawn(short())     # it raises in the run task's done callback too
        await asyncio.sleep(0)
        assert execution_slots.task_count() == 0
        driver = headless_driver.HeadlessDriver("r-1")   # and in the browser's reservation
        assert driver in headless_driver.RESERVED
        await driver.stop()
        assert driver not in headless_driver.RESERVED

    run(scenario())


def test_the_last_run_task_ending_lifts_the_protection_at_once(agent, monkeypatch):
    """A run task's done callback notifies after its bookkeeping, so the notification
    sees no task left and the clear goes out at once, not only at the next minute check."""
    from backend import execution_slots
    m = agents_manager(agent, monkeypatch)
    agent.answer(on(), OFF)

    async def scenario():
        async def short():
            await asyncio.sleep(0.05)
        task = execution_slots.spawn(short())    # work counted: the notification enables
        await m._call
        assert m.left() > 0
        await task                                # the task ends; its done callback notifies with no task left
        await asyncio.sleep(0)
        await m._call

    run(scenario())
    assert agent.puts() == [ENABLE, {"ProtectionEnabled": False}]
