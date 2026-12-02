"""REQ-594 clause 11, step 6 part 4 (a): the app's gate for new work (backend/execution_slots.py) and the
controller's one mutating call, POST /_control/admission (backend/control.py). TC-REQ-594-78.
"""
import ast
import asyncio
import json
from pathlib import Path

import pytest

from backend import agent_runs, control, execution_slots

ROOT = Path(__file__).resolve().parents[2]
CREDENTIAL = "fedcba9876543210" * 4
TASK = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "ab" * 16
ME = (TASK, "start-1")
AUTH = [(b"x-testrobin-control", CREDENTIAL.encode())]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name, value in (("_closed", False), ("_gate_seq", None), ("_gate_error", None), ("_holder", None)):
        monkeypatch.setattr(execution_slots, name, value)
    monkeypatch.setattr(execution_slots, "_tasks", set())
    monkeypatch.setattr(execution_slots, "_activity", lambda: None)

    async def named():
        return None
    monkeypatch.setattr("backend.run_sweep.refusal", named)


def post(app, body, headers=AUTH, method="POST", path="/_control/admission", chunks=None):
    sent, parts = [], list(chunks or [body if isinstance(body, bytes) else json.dumps(body).encode()])

    async def receive():
        data = parts.pop(0)
        return {"type": "http.request", "body": data, "more_body": bool(parts)}

    async def send(message):
        sent.append(message)
    sc = {"type": "http", "path": path, "method": method, "headers": list(headers), "query_string": b""}
    asyncio.run(app(sc, receive, send))
    return sent[0]["status"], json.loads(sent[1]["body"]), dict(sent[0]["headers"])


def mounted(counts=None, identity=ME):
    async def inner(scope, receive, send):
        raise AssertionError("passed on")
    seen = counts if counts is not None else {"admission_held": False, "browser_reserved": False, "run_tasks": 0}
    return control.mount(inner, credential=CREDENTIAL, work_counts=lambda: dict(seen), identity=lambda: identity)


def cmd(admission="closed", seq=1, task=TASK, start="start-1"):
    return {"admission": admission, "task": task, "start": start, "seq": seq}


async def nothing():
    return None


def test_closed_new_work_is_refused_and_work_already_admitted_goes_on():
    async def scenario():
        lease = execution_slots.acquire()               # a folder run, admitted before the close
        execution_slots.set_gate(True, 1)
        assert execution_slots.held()                   # closing released nothing
        with execution_slots.activate(lease):
            assert execution_slots.closed() and not execution_slots.refusing()
            child = execution_slots.spawn(nothing())    # it goes on sequencing its children
        with pytest.raises(execution_slots.Closed):     # the same call without the lease is new work
            execution_slots.spawn(nothing())
        with pytest.raises(execution_slots.Closed):
            execution_slots.acquire()
        assert execution_slots.refusing() and execution_slots.closed()
        await child
        execution_slots.release(lease)
        with pytest.raises(execution_slots.Closed):
            execution_slots.acquire()
        execution_slots.set_gate(False, 2)
        execution_slots.release(execution_slots.acquire())
        await execution_slots.spawn(nothing())
    asyncio.run(scenario())


def test_a_refused_spawn_changes_no_counter_and_leaves_no_coroutine_behind():
    async def scenario():
        execution_slots.set_gate(True, 1)
        coroutine = nothing()
        with pytest.raises(execution_slots.Closed) as refused:
            execution_slots.spawn(coroutine, ["s1"])
        assert str(refused.value) == execution_slots.SLEEPING and isinstance(refused.value, execution_slots.Busy)
        assert execution_slots.task_count() == 0 and not execution_slots.session_busy("s1")
        assert coroutine.cr_frame is None               # closed, so no "never awaited" and nothing runs later
    asyncio.run(scenario())


def test_a_lease_inherited_by_a_task_and_released_since_is_no_exception():
    """A child task keeps the lease in its context after the release."""
    async def scenario():
        lease = execution_slots.acquire()

        async def child():
            await asyncio.sleep(0)                      # by now the parent has released the lease
            execution_slots.set_gate(True, 1)
            assert execution_slots._current.get() is lease and not execution_slots.held()
            with pytest.raises(execution_slots.Closed):
                execution_slots.spawn(nothing())
        with execution_slots.activate(lease):
            task = asyncio.ensure_future(child())
        execution_slots.release(lease)
        await task
    asyncio.run(scenario())


@pytest.mark.parametrize("env, expected", [({}, (False, None)), ({"ADMISSION_AT_START": "open"}, (False, None)), ({"ADMISSION_AT_START": "closed"}, (True, None)),
                                           ({"ADMISSION_AT_START": ""}, (True, "error")), ({"ADMISSION_AT_START": "Closed"}, (True, "error")),
                                           ({"ADMISSION_AT_START": "true"}, (True, "error"))])
def test_how_a_task_starts_is_read_once_and_a_malformed_setting_closes_loudly(env, expected):
    shut, error = execution_slots._at_start(env)
    assert shut is expected[0] and (error is None) == (expected[1] is None)
    text = (ROOT / "backend" / "execution_slots.py").read_text()
    assert "_closed, _gate_error = _at_start()\n" in text      # at import, before any listener serves: no startup hook


def test_close_and_count_are_one_step_and_the_answer_names_the_process():
    counts = {"admission_held": True, "browser_reserved": False, "run_tasks": 2}
    seen = []

    def counting():
        seen.append(execution_slots.closed())           # the count is taken with the gate already set
        return dict(counts)
    assert not asyncio.iscoroutinefunction(control.apply)
    status, answer = control.apply(cmd(), ME, counting)
    assert status == 200 and seen == [True]
    assert answer == {"admission": "closed", "seq": 1, "error": None, "task": TASK, "start": "start-1", "work": counts, "busy": True}
    source = ast.parse((ROOT / "backend" / "control.py").read_text())
    (fn,) = [n for n in ast.walk(source) if isinstance(n, ast.FunctionDef) and n.name == "apply"]
    assert not [n for n in ast.walk(fn) if isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith))]


def test_the_command_through_the_control_path():
    counts = {"admission_held": False, "browser_reserved": False, "run_tasks": 1}
    app = mounted(counts)
    status, answer, headers = post(app, cmd("closed", 5))
    assert status == 200 and answer["admission"] == "closed" and answer["seq"] == 5 and answer["busy"] is True and headers[b"cache-control"] == b"no-store"
    counts["run_tasks"] = 0                              # the run ended meanwhile
    status, answer, _ = post(app, cmd("closed", 5))      # the same command again (its answer was lost): a FRESH count
    assert status == 200 and answer["busy"] is False and answer["seq"] == 5 and execution_slots.closed()
    status, answer, _ = post(app, cmd("open", 5))        # the same seq with the other state
    assert status == 409 and answer["detail"] == "stale" and answer["admission"] == "closed" and execution_slots.closed()
    status, answer, _ = post(app, cmd("open", 4))        # a late, older command
    assert status == 409 and execution_slots.closed() and answer["seq"] == 5
    status, answer, _ = post(app, cmd("open", 6))
    assert status == 200 and answer["admission"] == "open" and not execution_slots.closed()
    status, answer, _ = post(app, cmd("closed", 5))      # the late close cannot overtake the open
    assert status == 409 and not execution_slots.closed() and execution_slots.gate()["seq"] == 6


@pytest.mark.parametrize("asked, identity", [(cmd(task=TASK[:-1] + "0"), ME), (cmd(start="start-0"), ME), (cmd(), None), (cmd(), ("local", "start-1"))])
def test_a_command_for_another_task_or_another_process_or_without_an_established_name_changes_nothing(asked, identity):
    """A container restarted inside the same task is another process: an old command must not reach its fresh gate."""
    status, answer, _ = post(mounted(identity=identity), asked)
    assert status == 409 and answer["detail"] == "not this process" and not execution_slots.closed() and execution_slots.gate()["seq"] is None


def test_outside_ecs_and_before_the_name_is_established_the_process_has_no_identity(monkeypatch):
    from backend import run_owner, run_sweep

    class Keeper:
        read_arn, owner = None, run_owner.owner_of(None, "s")
    monkeypatch.setattr(run_sweep, "_shared", None)
    assert control.own_identity() is None and run_sweep.established() is None
    monkeypatch.setattr(run_sweep, "_shared", Keeper)
    assert control.own_identity() is None                # "local": no task to name
    Keeper.owner = run_owner.owner_of(TASK, "s")
    assert control.own_identity() == (TASK, "s")
    Keeper.read_arn = lambda: None                       # still to be found out
    assert control.own_identity() is None


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", json.dumps({**cmd(), "seq": True}).encode(), json.dumps({**cmd(), "seq": -1}).encode(),
                                  json.dumps({**cmd(), "seq": 1.0}).encode(), json.dumps({**cmd(), "admission": "shut"}).encode(),
                                  json.dumps({**cmd(), "extra": 1}).encode(), json.dumps({k: v for k, v in cmd().items() if k != "start"}).encode(),
                                  json.dumps({**cmd(), "task": 5}).encode(), b" " * 2000 + json.dumps(cmd()).encode()])
def test_anything_that_is_not_exactly_a_command_changes_nothing(body):
    status, answer, _ = post(mounted(), body)
    assert status == 400 and not execution_slots.closed() and execution_slots.gate()["seq"] is None


def test_a_body_in_pieces_is_read_whole_and_one_that_grows_too_long_is_refused():
    whole = json.dumps(cmd()).encode()
    assert post(mounted(), None, chunks=[whole[:10], whole[10:]])[0] == 200 and execution_slots.closed()
    execution_slots.set_gate(False, None)
    assert post(mounted(), None, chunks=[b" " * 600, b" " * 600, whole])[0] == 400 and not execution_slots.closed()


@pytest.mark.parametrize("headers, method, path", [([], "POST", "/_control/admission"), ([(b"x-testrobin-control", b"0" * 64)], "POST", "/_control/admission"),
                                                  (AUTH, "GET", "/_control/admission"), (AUTH, "PUT", "/_control/admission"),
                                                  (AUTH, "POST", "/_control/quiescence"), (AUTH, "POST", "/_control/admission/")])
def test_without_the_credential_or_with_another_method_or_path_it_does_not_exist(headers, method, path):
    status, answer, _ = post(mounted(), cmd(), headers=headers, method=method, path=path)
    assert status == 404 and answer == {"detail": "Not Found"} and not execution_slots.closed()


def test_a_lost_answer_is_recovered_by_the_read_side_and_a_start_error_is_shown(monkeypatch):
    app = mounted({"admission_held": False, "browser_reserved": False, "run_tasks": 0})
    post(app, cmd("closed", 9))
    monkeypatch.setattr(control, "own_identity", lambda: ("another", "one"))     # the mounted identity is the one used
    monkeypatch.setattr(execution_slots, "_gate_error", "ADMISSION_AT_START is neither open nor closed; admission is closed")
    status, answer, _ = post(app, b"", method="GET", path="/_control/quiescence")
    assert status == 200 and answer["gate"] == {"admission": "closed", "seq": 9, "error": execution_slots._gate_error, "task": TASK, "start": "start-1",
                                                "work": answer["work"], "busy": False}


def test_closing_is_not_activity_and_cancels_nothing(monkeypatch):
    touched = []
    monkeypatch.setattr(execution_slots, "_activity", lambda: touched.append(1))

    async def scenario():
        running = execution_slots.spawn(asyncio.sleep(0.01))
        touched.clear()
        status, answer = control.apply(cmd(), ME, control.work)
        assert status == 200 and answer["work"]["run_tasks"] == 1 and answer["busy"] is True and touched == [] and not running.cancelled()
        await running
        assert control.apply(cmd(), ME, control.work)[1]["busy"] is False
    asyncio.run(scenario())


def test_an_agents_start_says_that_testrobin_is_about_to_sleep(monkeypatch):
    execution_slots.set_gate(True, 1)
    runner = agent_runs.Runner.__new__(agent_runs.Runner)
    with pytest.raises(agent_runs.Refused) as refused:
        asyncio.run(runner.start([], "t", "mcp"))
    assert str(refused.value) == "Refused: " + execution_slots.SLEEPING and str(refused.value) != agent_runs.BUSY


@pytest.mark.parametrize("route", ["start_run", "start_batch_run", "start_parallel_run"])
def test_each_direct_start_route_checks_the_gate_before_it_makes_anything_and_does_not_await_after(route):
    """The three routes that reach spawn() directly: the gate is asked after their last await, so the check and the
    spawn are one turn of the event loop and a refusal leaves no row, evidence or reserved browser behind."""
    tree = ast.parse((ROOT / "backend" / "main.py").read_text())
    (fn,) = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == route]
    checks = [n for n in fn.body if isinstance(n, ast.If) and "execution_slots.refusing()" in ast.unparse(n.test)]
    assert len(checks) == 1 and "SLEEPING" in ast.unparse(checks[0]) and "409" in ast.unparse(checks[0])
    after = fn.body[fn.body.index(checks[0]) + 1:]

    def awaits(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return []
        found = [node] if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith)) else []
        return found + [a for child in ast.iter_child_nodes(node) for a in awaits(child)]
    assert [a for statement in after for a in awaits(statement)] == []
    assert any("execution_slots.spawn(" in ast.unparse(statement) for statement in after)


def test_a_folder_run_is_refused_with_the_same_words():
    from fastapi import HTTPException

    from backend import folder_runs
    execution_slots.set_gate(True, 1)
    user = type("U", (), {"role": "member", "org_id": "o1"})()
    with pytest.raises(HTTPException) as refused:
        folder_runs.start("f1", user, [], None)
    assert refused.value.status_code == 409 and refused.value.detail == execution_slots.SLEEPING


@pytest.mark.parametrize("gate_closed", [False, True])
def test_the_readiness_answer_names_the_process_that_read_the_database(gate_closed):
    """The owner's contract I6 (the step 6 owner design): ready and the identity are ONE
    answer, and a closed gate does not keep the app from answering it."""
    async def inner(scope, receive, send):
        raise AssertionError("passed on")
    order = []

    def read():
        order.append("database")
        return True

    def who():
        order.append("identity")
        return ME
    app = control.mount(inner, credential=CREDENTIAL, work_counts=dict, ready=read, identity=who)
    if gate_closed:
        execution_slots.set_gate(True, 3)
    status, answer, headers = post(app, b"", method="GET", path="/_control/ready")
    assert status == 200 and answer == {"ready": True, "task": TASK, "start": "start-1"} and headers[b"cache-control"] == b"no-store"
    assert order == ["database", "identity"]               # the identity is the one in force when the read has been made


@pytest.mark.parametrize("ready, identity, expected", [
    (lambda: False, ME, {"ready": False, "task": TASK, "start": "start-1"}),
    (lambda: 1 / 0, ME, {"ready": False, "task": TASK, "start": "start-1"}),          # a database read that fails is not ready, and is still this process's answer
    (lambda: True, None, {"ready": True, "task": None, "start": None}),               # no established name: nothing to bind; the owner refuses such a ready
])
def test_a_failed_read_and_an_unavailable_identity_are_said_as_they_are(ready, identity, expected):
    async def inner(scope, receive, send):
        raise AssertionError("passed on")
    app = control.mount(inner, credential=CREDENTIAL, work_counts=dict, ready=ready, identity=lambda: identity)
    status, answer, _ = post(app, b"", method="GET", path="/_control/ready")
    assert status == 200 and answer == expected
