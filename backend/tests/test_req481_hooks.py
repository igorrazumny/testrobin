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
        self.calls, self.refuse, self.sealed = [], False, []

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

    def seal(self, run_id):
        if self.refuse:
            raise evidence_store.Unavailable("refused")
        self.sealed.append(run_id)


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
def logged():
    """What the app's logger wrote, read with a handler of its own: that logger does not pass its lines on, so
    pytest's caplog sees them only while nothing has imported the app."""
    lines = []

    class Keep(logging.Handler):
        def emit(self, entry):
            lines.append(entry)
    log, handler = logging.getLogger("testrobin"), Keep(level=logging.DEBUG)
    before = log.level
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    yield lines
    log.removeHandler(handler)
    log.setLevel(before)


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


def test_a_store_that_refuses_everything_changes_nothing_of_the_run(worker, store, engine, logged):
    async def go(refuse):
        store.refuse = refuse
        run_id, answer = await start()
        await ended()
        return run_id, answer, m.active_evidence[run_id].to_dict(), engine["runs"][run_id].status

    _, good_answer, good_record, good_status = asyncio.run(go(False))
    assert worker.drain(5) == 0
    run_id, answer, record, status = asyncio.run(go(True))
    assert worker.drain(5) == 0
    assert worker.state(run_id) == "incomplete"
    assert any("REQ-481" in r.getMessage() and run_id in r.getMessage() and r.levelno == logging.ERROR for r in logged)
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


@pytest.fixture
def rows(monkeypatch):
    """Database mode with a session that keeps what is added: the runs' rows by id, and the steps' rows."""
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
    mirrored = []
    monkeypatch.setattr(m, "_mirror_run_status_to_db", lambda run, db_run_id: mirrored.append(db_run_id))
    return types.SimpleNamespace(runs=lambda: {row.id: row for row in added if hasattr(row, "evidence")},
                                 steps=lambda: [row.run_id for row in added if hasattr(row, "step_order")],
                                 mirrored=mirrored)


async def start_and_end(visitor=None, **more):
    token = dv.CURRENT.set(visitor) if visitor else None
    try:
        run_id, _ = await start(**more)
    finally:
        if token:
            dv.CURRENT.reset(token)
    await ended()
    return run_id


def test_every_kept_run_has_its_row_with_the_mark_from_its_creation(worker, store, engine, rows):
    visitor = dv.register()
    try:
        of_an_app = asyncio.run(start_and_end(app_id="app-1"))
        of_an_agent = asyncio.run(start_and_end())                  # as MCP and A2A start a run: no application, no test case
        demo_of_an_app = asyncio.run(start_and_end(visitor, app_id="app-1"))
        demo_alone = asyncio.run(start_and_end(visitor))
    finally:
        dv.reset()
    assert worker.drain(5) == 0
    made = rows.runs()
    assert made[of_an_app].evidence == "durable-v1" == evidence_store.MARK
    assert made[of_an_agent].evidence == "durable-v1" and made[of_an_agent].org_id == USER.org_id
    from backend import run_owner, run_sweep                       # REQ-481 clause 6: each row is this process's from its insert
    for row in made.values():
        assert row.owner == run_sweep.shared().owner and row.owner.endswith("#" + run_owner.START_ID)
        assert row.heartbeat_at is not None
    assert made[demo_of_an_app].evidence is None and demo_alone not in made      # a visitor's run is never marked
    assert worker.state(of_an_agent) == "stored" and of_an_agent in rows.mirrored   # its row gets its end like any other
    # Steps go to the database as before REQ-481: for a run of an application or test case, not for an agent's.
    assert set(rows.steps()) == {of_an_app}


def test_a_kept_run_whose_saves_all_fail_still_has_its_marked_row(worker, store, engine, rows):   # told apart after a restart
    store.refuse = True
    run_id = asyncio.run(start_and_end())
    assert worker.drain(5) == 0 and worker.state(run_id) == "incomplete" and store.calls == []
    assert rows.runs()[run_id].evidence == "durable-v1"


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


def test_a_named_bucket_whose_store_cannot_be_made_keeps_the_run_and_reads_incomplete(engine, monkeypatch, logged):
    def broken(*a, **k):
        raise RuntimeError("no region, sentinel-text")
    monkeypatch.setenv("EVIDENCE_BUCKET", "a-bucket")
    monkeypatch.setattr(persist, "_shared", None)
    monkeypatch.setattr(evidence_store, "from_environment", broken)
    run_id = asyncio.run(_start_and_end())
    assert persist.shared().drain(5) == 0
    assert persist.shared().state(run_id) == "incomplete"         # kept, and it says so: never "not kept"
    assert engine["runs"][run_id].status.value not in ("running", "pending")
    text = "\n".join(r.getMessage() for r in logged)
    assert "sentinel-text" not in text and "could not be made" in text


def test_a_batch_runs_children_are_not_kept(worker, store, monkeypatch):   # this route records no step and makes no row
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
    assert store.calls == [] and all(run is None for run in worker.runs.values())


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
def test_the_process_waits_for_the_worker_last_and_says_what_it_was_told(logged, answer, level, words):
    worker = Draining(answer)
    assert serve.save_evidence_before_exit(worker) == answer
    assert worker.calls == 1
    said = [r for r in logged if "REQ-481" in r.getMessage()]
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


@pytest.mark.parametrize("the_wait", ["works", "fails too"])
def test_main_waits_for_the_evidence_also_when_a_listener_ends_with_an_error(monkeypatch, the_wait, logged):
    order = []
    import backend.db_wait as db_wait
    monkeypatch.setattr(serve, "tls_files", lambda: None)
    monkeypatch.setattr(db_wait, "wait_for_database", lambda: None)
    monkeypatch.setattr(serve, "listeners", lambda app, tls: [])

    async def run(servers):
        order.append("served")
        raise RuntimeError("the listener broke")

    def wait():
        order.append("evidence")
        if the_wait == "fails too":
            raise ValueError("the wait broke")
    monkeypatch.setattr(serve, "run", run)
    monkeypatch.setattr(serve, "save_evidence_before_exit", wait)
    with pytest.raises(RuntimeError, match="the listener broke"):      # what ended the servers is what the process ends with
        serve.main()
    assert order == ["served", "evidence"]
    assert (the_wait == "fails too") == any("the wait for the evidence at shutdown failed" in r.getMessage() for r in logged)


def test_a_stopping_server_closes_open_connections_after_a_bounded_wait():
    for listener in serve.listeners(app=lambda *a: None, tls=None, port=0):
        assert listener.config.timeout_graceful_shutdown == serve.GRACEFUL
    assert 0 < serve.GRACEFUL <= 15                                # an open run page cannot hold the process back


# --- a run taken from this process writes nothing more (backend/run_sweep.py rule 7) ----------
def test_a_run_taken_from_this_process_writes_no_step_row_no_evidence_no_seal_and_no_trace(worker, store, engine, rows, monkeypatch):
    from backend import run_sweep
    keeper = run_sweep.Keeper("this-process#1", None, lambda: None)
    monkeypatch.setattr(run_sweep, "_shared", keeper)
    traces = []
    monkeypatch.setattr(m, "save_trace", lambda data: traces.append(data["run_id"]))
    taken = []

    def fenced(run):                                   # what backend/serve.py's keep_runs does when the keeper sees it taken
        assert worker.drain(5) == 0                    # record 0 is stored: that is what the store held when it was taken
        taken.append(len(store.calls))
        keeper.lose(run.run_id)
        worker.abandon(run.run_id)
        run.abort_requested = True
    engine["first"] = fenced
    run_id = asyncio.run(start_and_end(app_id="app-1"))
    assert worker.drain(5) == 0
    assert rows.steps() == []                                              # no step row,
    assert len(store.calls) == taken[0] and store.sealed == []             # nothing more of its evidence, no seal,
    assert traces == []                                                    # and no trace
    assert [c for c in store.calls if c[0] == "record"] and all(c[2] == 0 for c in store.calls if c[0] == "record")
    control = asyncio.run(start_and_end(app_id="app-1")) if not engine.update(first=None) else None
    assert worker.drain(5) == 0 and rows.steps() == [control, control] and traces == [control] and store.sealed == [control]


def test_an_end_the_row_refuses_makes_the_run_lost_and_abandons_its_evidence(worker, store, monkeypatch):
    from backend import run_sweep
    import backend.db as db
    keeper = run_sweep.Keeper("this-process#1", None, lambda: None)
    monkeypatch.setattr(run_sweep, "_shared", keeper)
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([types.SimpleNamespace(close=lambda: None)]))
    monkeypatch.setattr(run_sweep, "end", lambda *a, **k: "taken")         # the row says it is no longer this process's running run
    run = m.ExecutionRun("run-x", "s", [])
    run.ensure_terminal()
    record = m.EvidenceRecord("run-x", "A run", "api")
    worker.begin("run-x", record, durable=True)
    assert worker.drain(5) == 0
    before = list(store.calls)
    m._mirror_run_status_to_db(run, "run-x")
    assert run_sweep.lost("run-x") is True
    record.finalize()
    worker.final("run-x", run.status.value)
    assert worker.drain(5) == 0 and store.calls == before and store.sealed == []
    assert m._trace_unless_demo(run) is None                               # and its trace is not written either


def test_an_end_that_could_not_be_written_for_an_unknown_reason_is_not_a_loss(worker, store, monkeypatch):
    from backend import run_sweep
    import backend.db as db
    keeper = run_sweep.Keeper("this-process#1", None, lambda: None)
    monkeypatch.setattr(run_sweep, "_shared", keeper)
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([types.SimpleNamespace(close=lambda: None)]))
    monkeypatch.setattr(run_sweep, "end", lambda *a, **k: "unknown")
    run = m.ExecutionRun("run-y", "s", [])
    run.ensure_terminal()
    record = m.EvidenceRecord("run-y", "A run", "api")
    worker.begin("run-y", record, durable=True)
    m._mirror_run_status_to_db(run, "run-y")
    assert run_sweep.lost("run-y") is False
    record.finalize()
    worker.final("run-y", run.status.value)
    assert worker.drain(5) == 0 and store.sealed == ["run-y"]              # its evidence is saved and sealed as usual


def test_the_app_hands_the_runs_warnings_over_with_its_final_record(worker, store, engine):   # clause 1a
    written = []
    plain = store.write_record
    store.write_record = lambda run_id, stored: (written.append(dict(stored)), plain(run_id, stored))[1]
    engine["first"] = lambda run: run.warnings.append({"type": "popup", "text": "A dialog opened."})
    asyncio.run(start_and_end())
    assert worker.drain(5) == 0
    assert written[-1]["final"] is True and written[-1]["warnings"] == [{"type": "popup", "text": "A dialog opened."}]
    assert written[-1]["ended"] in ("completed", "aborted", "failed") and all("warnings" not in w for w in written[:-1])
