"""REQ-481 clause 6a: in ECS a run is started only by a process that has established its own task's name.

The app's own routes run as they are (the fixtures of test_req481_hooks.py: only the engine, the browser and the
store are stand-ins); the keeper is the real one, with a task name that cannot be read, or can from some try on.
"""
import asyncio
import json
import types

import pytest

import backend.headless_driver as hd
import backend.main as m
from backend import agent_runs, browser_sessions, execution_slots, folder_runs, run_owner
from backend import run_sweep as sweep
from backend.routes import folders as folder_routes
from backend.tests.test_req481_hooks import USER, ended, engine, rows, start, store, worker  # noqa: F401 - fixtures

ARN = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "a" * 32


@pytest.fixture
def name(monkeypatch):
    """This process's keeper in ECS, with a task name that reads from the try numbered `known_from` on (never, at
    first). `tries` counts the reads; `browsers` the browsers made."""
    state = types.SimpleNamespace(tries=0, known_from=None, browsers=0)

    def read_arn():
        state.tries += 1
        if state.known_from is None or state.tries < state.known_from:
            raise ValueError("no task named")
        return ARN

    class Counted(hd.HeadlessDriver):
        def __init__(self, *a, **k):
            state.browsers += 1
            super().__init__(*a, **k)
    monkeypatch.setattr(sweep, "_shared", None)
    monkeypatch.setattr(sweep, "IDENTITY_WAIT_S", 0.05)
    monkeypatch.setattr(sweep, "IDENTITY_PAUSE_S", 0.01)
    state.keeper = sweep.shared(sessions=lambda: None, read_arn=read_arn, ecs_client=lambda: "an ECS client")
    state.count_browsers = lambda: monkeypatch.setattr(hd, "HeadlessDriver", Counted)
    yield state
    monkeypatch.setattr(sweep, "_shared", None)


def refused(answer):
    """The one answer clause 6a allows: retryable, and not one REQ-594's edge reads as waking."""
    assert answer.status_code == 500 and answer.status_code not in (502, 503, 504)
    assert answer.headers["Retry-After"] == "60"
    assert json.loads(answer.body) == {"error": "TestRobin is starting and cannot run tests yet. Try again in a minute.", "retry": True}
    return True


def test_a_process_that_cannot_read_its_name_starts_no_run_makes_no_row_and_no_browser(name, worker, store, engine, rows):
    name.count_browsers()

    async def go():
        answer = await m.start_run(m.StartRunRequest(session_id="none", headless=True, steps=[{"intent": "x"}],
                                                     script_text="x", app_id="app-1"), authorization=None)
        return answer, execution_slots.task_count()
    answer, tasks = asyncio.run(go())
    assert refused(answer) and tasks == 0
    assert rows.runs() == {} and rows.steps() == [] and name.browsers == 0 and engine["runs"] == {}
    assert store.calls == []
    assert name.tries >= 3                                                 # the keeper's making, then more than one try within the wait
    assert name.keeper.owner.startswith("unreadable-")                     # the placeholder, which no row bears


def test_the_wait_is_bounded(name):
    async def go():
        loop = asyncio.get_running_loop()
        began = loop.time()
        return await sweep.refusal(), loop.time() - began
    answer, took = asyncio.run(go())
    assert refused(answer) and took < 1.0


def test_trying_again_once_the_name_is_known_makes_one_run_under_the_real_name(name, worker, store, engine, rows):
    async def go():
        first = await m.start_run(m.StartRunRequest(session_id="none", headless=True, steps=[{"intent": "x"}],
                                                    script_text="x"), authorization=None)
        second = await m.start_run(m.StartRunRequest(session_id="none", headless=True, steps=[{"intent": "x"}],
                                                     script_text="x"), authorization=None)
        name.known_from = 0                                                # the endpoint answers now
        run_id, third = await start()
        await ended()
        return first, second, run_id
    first, second, run_id = asyncio.run(go())
    assert refused(first) and refused(second)
    made = rows.runs()
    assert list(made) == [run_id]                                          # the two refusals left nothing: one run, not three
    assert made[run_id].owner == ARN + "#" + run_owner.START_ID == name.keeper.owner
    assert name.keeper.owners.me == ARN and name.keeper.read_arn is None and name.keeper.names == {name.keeper.owner}


def test_a_name_that_reads_during_the_wait_lets_the_run_start(name, worker, store, engine, rows):
    name.known_from = 3                                                    # the third try, inside the bounded wait

    async def go():
        run_id, answer = await start()
        await ended()
        return run_id
    run_id = asyncio.run(go())
    assert rows.runs()[run_id].owner.startswith(ARN) and name.tries == 3
    tries = name.tries
    asyncio.run(sweep.refusal())
    assert name.tries == tries                                             # established: asked no more


def test_outside_ecs_nothing_is_refused_and_nothing_waits(monkeypatch, worker, store, engine, rows):
    monkeypatch.setattr(sweep, "_shared", None)
    k = sweep.shared(sessions=lambda: None, read_arn=lambda: None, ecs_client=lambda: 1 / 0)
    assert asyncio.run(sweep.refusal(wait_s=0)) is None and k.owner.startswith("local#")

    async def go():
        run_id, _ = await start()
        await ended()
        return run_id
    run_id = asyncio.run(go())
    assert rows.runs()[run_id].owner == k.owner
    monkeypatch.setattr(sweep, "_shared", None)


def test_a_batch_is_refused_before_its_test_cases_are_read_or_anything_is_started(name, monkeypatch):
    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: 1 / 0)                       # reading the cases would fail the test
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: USER)
    monkeypatch.setitem(m.active_connections, "s-1", object())
    monkeypatch.setattr(browser_sessions, "owned_by", lambda *a: True)
    spawned = []
    monkeypatch.setattr(execution_slots, "spawn", lambda *a, **k: spawned.append(a))
    answer = asyncio.run(m.start_batch_run(m.BatchRunRequest(session_id="s-1", test_case_ids=["tc-1"]), authorization=None))
    assert refused(answer) and spawned == []


def test_a_parallel_run_is_refused_before_anything_is_started(name, monkeypatch):
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: USER)
    monkeypatch.setitem(m.active_connections, "s-1", object())
    monkeypatch.setattr(browser_sessions, "owned_by", lambda *a: True)
    spawned = []
    monkeypatch.setattr(execution_slots, "spawn", lambda *a, **k: spawned.append(a))
    answer = asyncio.run(m.start_parallel_run(m.ParallelRunRequest(session_ids=["s-1"], steps=[{"intent": "x"}]), authorization=None))
    assert refused(answer) and spawned == []


def test_a_suite_run_is_refused_as_a_whole_before_its_job_exists(name, monkeypatch):
    import contextlib

    @contextlib.contextmanager
    def organization_db(authorization):
        yield object(), USER
    monkeypatch.setattr(folder_routes.folders, "organization_db", organization_db)
    monkeypatch.setattr(folder_routes.folders, "snapshot", lambda db, org, folder: [{"id": "c1"}])
    started = []
    monkeypatch.setattr(folder_runs, "start", lambda *a, **k: started.append(a))
    answer = asyncio.run(folder_routes.run_folder("f-1", folder_routes.FolderRunRequest(), authorization=None))
    assert refused(answer) and started == [] and folder_runs.RUNS == {}


def test_a_suites_case_and_an_agents_run_that_meet_the_refusal_say_why(name):
    """A suite already running, and MCP or A2A, start their runs through start_run and word its refusal."""
    answer = asyncio.run(sweep.refusal())
    assert folder_runs._response_error(answer) == sweep.UNAVAILABLE
    assert "TestRobin is starting and cannot run tests yet. Try again in a minute." in agent_runs._reason(answer)


def test_the_keeper_keeps_trying_for_the_name_and_then_for_the_client(name):
    made = []
    name.keeper.make_ecs = lambda: made.append(1) or "an ECS client"
    name.keeper.sessions = lambda: types.SimpleNamespace(close=lambda: None, execute=lambda *a, **k: 1 / 0, query=lambda *a: 1 / 0)
    name.keeper.once()
    assert name.keeper.owner.startswith("unreadable-") and made == [] and name.tries == 2
    name.known_from = 0
    name.keeper.once()
    assert name.keeper.owner == ARN + "#" + run_owner.START_ID and name.keeper.owners.ecs == "an ECS client" and made == [1]
    tries = name.tries
    name.keeper.once()
    assert name.tries == tries and made == [1]                             # known now: asked no more


# --- The wait is each request's own, and nothing checked before it goes stale ----------
def test_a_slow_read_and_many_requests_at_once_each_end_at_their_own_deadline(name):
    import time as clock
    slow = {"reads": 0}

    def read_arn():
        slow["reads"] += 1
        clock.sleep(0.6)                                                   # a metadata endpoint that hangs
        raise ValueError("no task named")
    name.keeper.read_arn = read_arn

    async def go():
        loop = asyncio.get_running_loop()

        async def one():
            began = loop.time()
            return await sweep.refusal(), loop.time() - began
        return await asyncio.gather(*(one() for _ in range(8)))
    answers = asyncio.run(go())
    assert all(refused(answer) for answer, _ in answers)
    assert max(took for _, took in answers) < 0.3                          # 0.05 s each: none waits out the read, none queues
    assert slow["reads"] == 1                                              # one read at a time, the others do not pile up


def test_a_cold_process_whose_keeper_is_slow_to_make_is_refused_at_the_same_deadline(name, monkeypatch):
    import time as clock
    made, keeper = [], name.keeper
    monkeypatch.setattr(sweep, "_shared", None)

    def slow_shared(*a, **k):
        made.append(1)
        clock.sleep(0.6)                                                   # its first read of the name hangs
        return keeper
    monkeypatch.setattr(sweep, "shared", slow_shared)

    async def go():
        loop = asyncio.get_running_loop()
        began = loop.time()
        return await sweep.refusal(), loop.time() - began
    answer, took = asyncio.run(go())
    assert refused(answer) and took < 0.3 and made == [1]


def test_an_established_name_answers_without_giving_way(name):
    name.known_from = 0
    assert name.keeper.identify() is True
    step = sweep.refusal().__await__()
    with pytest.raises(StopIteration) as done:                             # finished on its first step: no await was taken
        next(step)
    assert done.value.value is None


def test_a_session_that_goes_away_during_the_wait_is_answered_as_not_connected(name, monkeypatch):
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: USER)
    monkeypatch.setattr(browser_sessions, "owned_by", lambda *a: True)
    monkeypatch.setattr(execution_slots, "spawn", lambda *a, **k: 1 / 0)
    read = name.keeper.read_arn

    def the_session_leaves_then_the_name_reads():
        m.active_connections.pop("s-1", None)
        name.known_from = 0
        return read()
    for ask, expected in ((lambda: m.start_parallel_run(m.ParallelRunRequest(session_ids=["s-1"], steps=[{"intent": "x"}]), authorization=None),
                           {"error": "Sessions not connected: ['s-1']"}),
                          (lambda: m.start_batch_run(m.BatchRunRequest(session_id="s-1", test_case_ids=["tc-1"]), authorization=None),
                           {"error": "No session connected: s-1"})):
        import backend.db as db
        monkeypatch.setattr(db, "use_db", lambda: True)
        monkeypatch.setitem(m.active_connections, "s-1", object())
        monkeypatch.setattr(sweep, "_shared", None)
        name.known_from, name.tries = None, 0
        keeper = sweep.shared(sessions=lambda: None, read_arn=read, ecs_client=lambda: "an ECS client")
        keeper.read_arn = the_session_leaves_then_the_name_reads
        assert asyncio.run(ask()) == expected                              # no KeyError, and nothing started
