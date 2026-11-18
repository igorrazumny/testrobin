"""REQ-481: a run saves its evidence as it goes: the hooks in backend/main.py and the wait at shutdown.

The app's own start_run and start-batch run as they are; only the engine, the browser and the store are stand-ins.
The worker is the real one (backend/evidence_persist.py) with its own thread.
"""
import asyncio
import base64
import logging
import types

import pytest

import backend.headless_driver as hd
import backend.main as m
from backend import demo_visitors as dv
from backend import evidence_persist as persist
from backend import evidence_store, execution_slots, serve
from backend.orchestrator import StepResult, StepStatus

PNG = [b"\x89PNG one", b"\x89PNG two"]
USER = types.SimpleNamespace(id="u-1", org_id="org-1", email="a@b.example")


def url(data):
    return "data:image/png;base64," + base64.b64encode(data).decode()


class Store:
    """Records what the worker gives it, in order; refuses on request."""

    def __init__(self):
        self.calls, self.refuse = [], False

    def put_image(self, run_id, name, data):
        if self.refuse:
            raise evidence_store.Unavailable("refused")
        self.calls.append(("image", run_id))

    def write_record(self, run_id, stored):
        if self.refuse:
            raise evidence_store.Unavailable("refused")
        self.calls.append(("record", run_id, stored["sequence"], stored["final"], len(stored["steps"]),
                           stored["record"]["overall_status"]))
        return "written"


class Driver:
    def __init__(self, run_id=""):
        self.queue = asyncio.Queue()

    async def start(self):
        return self

    async def stop(self):
        pass

    async def ws_send(self, message):
        pass


def a_step(number, picture):
    result = StepResult(number)
    result.status = StepStatus.PASSED
    result.result_data = {"status": "done", "evidence": {"capture_semantics": 2, "actions": 1,
                                                          "before_screenshot": url(picture)}}
    return {"step_number": number, "intent": f"step {number}"}, result


@pytest.fixture
def store():
    return Store()


@pytest.fixture
def worker(store, monkeypatch):
    """The process's worker for this test, with the stand-in store; the app finds it through shared()."""
    made = persist.Persister(store)
    monkeypatch.setattr(persist, "_shared", made)
    return made


@pytest.fixture
def engine(monkeypatch):
    """What the engine does in a test: by default two steps with a picture each."""
    script = {"steps": [a_step(1, PNG[0]), a_step(2, PNG[1])], "first": None, "then": None, "runs": {}}

    async def agent_execute_run(run, ws_send, queue, on_step_complete=None):
        script["runs"][run.run_id] = run
        if script["first"] is not None:
            script["first"](run)
        for step, result in script["steps"]:
            on_step_complete(step, result)
        if script["then"] is not None:
            await script["then"](run)

    monkeypatch.setenv("HEADLESS_ENABLED", "true")
    monkeypatch.setattr(m, "agent_execute_run", agent_execute_run)
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: USER)
    monkeypatch.setattr(hd, "HeadlessDriver", Driver)

    async def no_narrative(self, *a, **k):
        return None
    monkeypatch.setattr(m.EvidenceRecord, "attach_narrative_async", no_narrative)
    return script


async def start(**more):
    request = m.StartRunRequest(session_id="none", headless=True, steps=[{"intent": "x"}], script_text="x", **more)
    answer = await m.start_run(request, authorization=None)
    return answer["run_id"], answer


async def ended():
    """Every run task of the app has ended."""
    for _ in range(400):
        if not execution_slots.task_count():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the run's task did not end")


def test_a_signed_in_run_saves_record_zero_each_step_and_the_final_record_in_order(worker, store, engine):
    async def go():
        run_id, answer = await start()
        await ended()
        return run_id, answer
    run_id, answer = asyncio.run(go())
    assert answer["status"] == "started"
    assert worker.drain(5) == 0
    records = [c for c in store.calls if c[0] == "record"]
    assert [c[2:5] for c in records] == [(0, False, 0), (1, False, 1), (2, False, 2), (3, True, 2)]
    assert records[-1][5] not in ("", "running", None)          # the final record is the finalized one
    assert len([c for c in store.calls if c[0] == "image"]) == 2
    assert worker.state(run_id) == "stored"


def test_a_demo_visitors_run_is_never_handed_to_the_store_whatever_happens_to_the_visitor(worker, store, engine):
    def forgotten(run):
        dv.leave(visitor)
        dv.RUN_OWNER.pop(run.run_id, None)        # from here on a lookup of the run's owner says: nobody's
        assert dv.owner(run.run_id) is None

    engine["first"] = forgotten                   # before the steps' hooks and the final one
    visitor = dv.register()

    async def go():
        token = dv.CURRENT.set(visitor)
        try:
            run_id, _ = await start()
        finally:
            dv.CURRENT.reset(token)
        await ended()
        return run_id
    try:
        run_id = asyncio.run(go())
    finally:
        dv.reset()
    assert worker.drain(5) == 0
    assert store.calls == [] and worker.state(run_id) is None


def test_a_store_that_refuses_everything_changes_nothing_of_the_run(worker, store, engine, caplog):
    async def go(refuse):
        store.refuse = refuse
        run_id, answer = await start()
        await ended()
        return run_id, answer, m.active_evidence[run_id].to_dict(), engine["runs"][run_id].status

    _, good_answer, good_record, good_status = asyncio.run(go(False))
    assert worker.drain(5) == 0
    with caplog.at_level(logging.ERROR, logger="testrobin"):
        run_id, answer, record, status = asyncio.run(go(True))
        assert worker.drain(5) == 0
    assert worker.state(run_id) == "incomplete"
    assert any("REQ-481" in r.message and run_id in r.getMessage() for r in caplog.records)
    assert status == good_status and set(answer) == set(good_answer) and answer["status"] == good_answer["status"]
    same = ("overall_status", "passed", "failed", "total_steps")
    assert {k: record.get(k) for k in same} == {k: good_record.get(k) for k in same}


@pytest.mark.parametrize("on_the_way_out", ["nothing more", "cancelled again", "an error"])
def test_a_run_that_is_cancelled_still_hands_over_its_final_record(worker, store, engine, monkeypatch, on_the_way_out):
    async def hang(run):
        await asyncio.sleep(60)
    engine["then"] = hang

    async def narrative(self, *a, **k):               # what runs after the record is finalized, before the hook
        if on_the_way_out == "cancelled again":
            raise asyncio.CancelledError()
        if on_the_way_out == "an error":
            raise RuntimeError("the narrative broke")
    monkeypatch.setattr(m.EvidenceRecord, "attach_narrative_async", narrative)

    async def go():
        run_id, _ = await start()
        for _ in range(200):
            if any(c[0] == "record" and c[2] == 2 for c in store.calls):
                break
            await asyncio.sleep(0.01)
        for task in list(execution_slots._tasks):
            task.cancel()                 # as at shutdown, when the loop cancels what still runs
        await ended()
        return run_id
    run_id = asyncio.run(go())
    assert worker.drain(5) == 0
    final = [c for c in store.calls if c[0] == "record" and c[3]]
    assert len(final) == 1 and final[0][4] == 2 and worker.state(run_id) == "stored"
    assert final[0][5] not in ("", "running", None)             # finalized before it was handed over


def test_the_runs_row_carries_the_mark_only_when_its_evidence_is_kept(worker, store, engine, monkeypatch):
    added = []

    class Session:
        def add(self, row):
            added.append(row)

        def commit(self):
            pass

        def close(self):
            pass

    import backend.applications as applications
    import backend.audit as audit
    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(applications, "get_application", lambda s, org, app_id: None)
    monkeypatch.setattr(audit, "log_action", lambda *a, **k: None)
    monkeypatch.setattr(m, "_mirror_run_status_to_db", lambda run, db_run_id: None)

    async def go(visitor):
        token = dv.CURRENT.set(visitor) if visitor else None
        try:
            run_id, _ = await start(app_id="app-1")
        finally:
            if token:
                dv.CURRENT.reset(token)
        await ended()
        return run_id

    visitor = dv.register()
    try:
        kept, demo = asyncio.run(go(None)), asyncio.run(go(visitor))
    finally:
        dv.reset()
    assert worker.drain(5) == 0
    rows = {row.id: row for row in added if hasattr(row, "evidence")}
    assert rows[kept].evidence == "durable-v1" == evidence_store.MARK
    assert rows[demo].evidence is None


def test_without_a_bucket_named_no_run_is_kept_and_the_row_carries_no_mark(engine, monkeypatch):
    monkeypatch.delenv("EVIDENCE_BUCKET", raising=False)
    monkeypatch.setattr(persist, "_shared", None)
    run_id = asyncio.run(_start_and_end())
    assert persist.shared().store is None and persist.shared().state(run_id) is None
    assert persist.shared() is persist.shared()                  # one worker per process


async def _start_and_end():
    run_id, _ = await start()
    await ended()
    return run_id


def test_a_named_bucket_whose_store_cannot_be_made_keeps_the_run_and_reads_incomplete(engine, monkeypatch, caplog):
    def broken(*a, **k):
        raise RuntimeError("no region, sentinel-text")
    monkeypatch.setenv("EVIDENCE_BUCKET", "a-bucket")
    monkeypatch.setattr(persist, "_shared", None)
    monkeypatch.setattr(evidence_store, "from_environment", broken)
    with caplog.at_level(logging.ERROR, logger="testrobin"):
        run_id = asyncio.run(_start_and_end())
        assert persist.shared().drain(5) == 0
    assert persist.shared().state(run_id) == "incomplete"         # kept, and it says so: never "not kept"
    assert engine["runs"][run_id].status.value not in ("running", "pending")
    assert "sentinel-text" not in caplog.text and "could not be made" in caplog.text


def test_a_batch_runs_children_are_begun_and_finalized(worker, store, monkeypatch):
    async def execute_run(run, send, queue):
        return None

    class Case:
        id, title, compiled_actions, steps, org_id = "tc-1", "A case", [{"intent": "x"}], None, "org-1"

    class Query:
        def filter(self, *a):
            return self

        def all(self):
            return [Case()]

    class Session:
        def query(self, model):
            return Query()

        def close(self):
            pass

    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(m, "execute_run", execute_run)
    monkeypatch.setattr(m, "save_trace", lambda *_: None)
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: USER)
    monkeypatch.setattr(m.browser_sessions, "owned_by", lambda *a: True)
    monkeypatch.setitem(m.active_connections, "sess", object())

    async def go():
        answer = await m.start_batch_run(m.BatchRunRequest(session_id="sess", test_case_ids=["tc-1"]), authorization=None)
        await ended()
        return answer
    answer = asyncio.run(go())
    assert answer["status"] == "started" and worker.drain(5) == 0
    assert [c[2:5] for c in store.calls] == [(0, False, 0), (1, True, 0)]


# --- the wait at shutdown (backend/serve.py) --------------------------------------------------------------------------
class Draining:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def drain(self):
        self.calls += 1
        return self.answer


@pytest.mark.parametrize("answer, level, words", [
    (0, logging.INFO, "every save that was handed over had finished"),
    (2, logging.ERROR, "2 run(s) still had evidence to save"),
    (None, logging.ERROR, "could not be told"),               # unknown is said as unknown, never as all saved
])
def test_the_process_waits_for_the_worker_last_and_says_what_it_was_told(caplog, answer, level, words):
    worker = Draining(answer)
    with caplog.at_level(logging.INFO, logger="testrobin"):
        assert serve.save_evidence_before_exit(worker) == answer
    assert worker.calls == 1
    said = [r for r in caplog.records if "REQ-481" in r.getMessage()]
    assert len(said) == 1 and said[0].levelno == level and words in said[0].getMessage()


def test_main_waits_for_the_evidence_after_the_servers_and_their_tasks_have_ended(monkeypatch):
    order = []
    import backend.db_wait as db_wait
    monkeypatch.setattr(serve, "tls_files", lambda: None)
    monkeypatch.setattr(db_wait, "wait_for_database", lambda: None)
    monkeypatch.setattr(serve, "listeners", lambda app, tls: [])

    async def run(servers):
        order.append("served")
    monkeypatch.setattr(serve, "run", run)
    monkeypatch.setattr(serve, "save_evidence_before_exit", lambda: order.append("evidence"))
    serve.main()
    assert order == ["served", "evidence"]


def test_a_stopping_server_closes_open_connections_after_a_bounded_wait():
    for listener in serve.listeners(app=lambda *a: None, tls=None, port=0):
        assert listener.config.timeout_graceful_shutdown == serve.GRACEFUL
    assert 0 < serve.GRACEFUL <= 15                                # an open run page cannot hold the process back
