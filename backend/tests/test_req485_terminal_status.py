"""REQ-485: a crashed/cancelled run must persist a terminal status, never "running".

`agent_execute_run` runs inside a bare try/finally with no top-level except, so an
unhandled exception (or a SIGTERM / asyncio cancellation) leaves `run.status ==
RUNNING`. The caller's finally then persists that, stranding the DB row as "running"
forever. `ExecutionRun.ensure_terminal()` coerces a still-live run to the FAILED
crash-terminal, leaving deliberate COMPLETED/ABORTED terminals (and any existing
status_message) untouched.
"""

import asyncio
from pathlib import Path

import pytest

from backend.orchestrator import ExecutionRun, RunStatus


def _run() -> ExecutionRun:
    return ExecutionRun("r1", "s1", [])


def test_ensure_terminal_coerces_running_to_failed():
    run = _run()
    run.status = RunStatus.RUNNING
    run.ensure_terminal()
    assert run.status == RunStatus.FAILED
    assert run.status_message  # a non-empty reason is recorded


def test_ensure_terminal_preserves_completed_and_aborted():
    for terminal in (RunStatus.COMPLETED, RunStatus.ABORTED):
        run = _run()
        run.status = terminal
        run.status_message = "original reason"
        run.ensure_terminal()
        assert run.status == terminal  # already-terminal status untouched
        assert run.status_message == "original reason"


def test_ensure_terminal_keeps_existing_status_message():
    run = _run()
    run.status = RunStatus.RUNNING
    run.status_message = "specific crash detail"
    run.ensure_terminal()
    assert run.status == RunStatus.FAILED
    assert run.status_message == "specific crash detail"  # not overwritten


def test_ensure_terminal_noop_on_already_failed():
    run = _run()
    run.status = RunStatus.FAILED
    run.status_message = "boom"
    run.ensure_terminal()
    assert run.status == RunStatus.FAILED
    assert run.status_message == "boom"


def test_failed_is_a_distinct_terminal_state():
    # crash-terminal FAILED must be its own value, distinct from a deliberate ABORT
    assert RunStatus.FAILED.value == "failed"
    assert RunStatus.FAILED != RunStatus.ABORTED


def test_ensure_terminal_coerces_pending_to_failed():
    # a run that crashed during setup, before reaching RUNNING, must not persist PENDING
    run = _run()
    run.status = RunStatus.PENDING
    run.ensure_terminal()
    assert run.status == RunStatus.FAILED


# --- consumer contract (AC#4): the trace save-guard must treat "failed" as terminal ---

def test_save_trace_rejects_running_but_accepts_failed(tmp_path, monkeypatch):
    import backend.traces as traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    # a still-running run is NOT terminal -> not persisted
    assert traces.save_trace({"run_id": "r1", "status": "running"}) is None
    # a crash-terminal failed run IS terminal -> persisted
    path = traces.save_trace({"run_id": "r2", "status": "failed"})
    assert path is not None and Path(path).exists()  # save_trace returns a path string


def test_coercion_then_save_trace_persists_failed(tmp_path, monkeypatch):
    # end-to-end contract: a run left RUNNING (what an unhandled exception produces)
    # is coerced by the finally's ensure_terminal(), then the trace consumer persists
    # it as a terminal "failed" — never "running".
    import backend.traces as traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    run = _run()
    run.status = RunStatus.RUNNING
    run.ensure_terminal()                      # the main.py finally step
    assert run.to_dict()["status"] == "failed"
    path = traces.save_trace(run.to_dict())    # the downstream consumer
    assert path is not None and Path(path).exists()  # save_trace returns a path string


# --- caller-level finalize path (REQ-485): persistence must run even
#     when a preceding cleanup step raises, and must mirror FAILED to the DB ---

def test_finalize_run_persists_trace_despite_record_finalize_raising(tmp_path, monkeypatch):
    import backend.main as main
    import backend.traces as traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    pushed = []
    monkeypatch.setattr(main, "push_run_event", lambda rid: pushed.append(rid))

    class _RaisingRecord:
        def finalize(self):
            raise RuntimeError("finalize boom")

    run = _run()
    run.status = RunStatus.RUNNING
    run.ensure_terminal()                                  # finally step 1: -> FAILED
    main._finalize_run(run, _RaisingRecord(), None, "r1")  # finally step 2: persist
    # record.finalize() raised, yet the durable trace was still written as "failed"
    day_files = list(tmp_path.glob("traces_*.jsonl"))
    assert day_files, "save_trace must run even when record.finalize() raises"
    assert '"status": "failed"' in day_files[0].read_text()
    assert pushed == ["r1"]  # SSE notify still fired


def _runs_table(tmp_path, monkeypatch):
    """The app's own Run table in a database of the test's own, and the keeper that names this process (REQ-481
    clause 6: a run's end is written by a conditional update, which a hand-made session cannot answer)."""
    import backend.audit as audit_mod
    import backend.db as db_mod
    import backend.main as main
    import backend.traces as traces
    from backend import run_sweep
    from backend.db.models import Base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{tmp_path / 'runs.db'}")
    Base.metadata.create_all(engine)
    make = sessionmaker(bind=engine)
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(main, "push_run_event", lambda rid: None)
    monkeypatch.setattr(db_mod, "use_db", lambda: True)
    monkeypatch.setattr(db_mod, "get_db", lambda: iter([make()]))
    audited = []
    monkeypatch.setattr(audit_mod, "log_action", lambda *a, **k: audited.append(a[1:]))
    monkeypatch.setattr(run_sweep, "_shared", run_sweep.Keeper("this-task#this-process", None, make))
    return make, audited


class _Record:
    def finalize(self, narrative_pending=False):
        pass


def test_finalize_run_mirrors_failed_status_to_db(tmp_path, monkeypatch):
    import backend.main as main
    from backend import run_sweep
    from backend.db.models import Run
    make, audited = _runs_table(tmp_path, monkeypatch)
    db = make()
    db.add(run_sweep.claim(Run(id="db-id-9", org_id="org1", status="running"), "this-task#this-process"))
    db.commit()
    run = _run()
    run.status = RunStatus.RUNNING
    run.ensure_terminal()
    main._finalize_run(run, _Record(), "db-id-9", "r9")
    db.expire_all()
    row = db.query(Run).filter(Run.id == "db-id-9").one()
    assert row.status == "failed"       # DB row mirrored to the terminal status
    assert row.result_summary and row.result_summary.get("status_message")  # crash reason kept
    assert row.finished_at is not None and audited == [("org1", None, "complete_run", "run", "db-id-9")]


def test_a_run_judged_interrupted_in_the_meantime_keeps_that_and_its_owner_writes_nothing(tmp_path, monkeypatch):   # REQ-481 clause 6
    import backend.main as main
    from backend import run_sweep
    from backend.db.models import Run
    make, audited = _runs_table(tmp_path, monkeypatch)
    db = make()
    db.add(run_sweep.claim(Run(id="db-id-9", org_id="org1", status="running"), "this-task#this-process"))
    db.commit()
    assert run_sweep.interrupt(db, "db-id-9", "this-task#this-process") is True     # a sweeper judged this owner gone
    run = _run()
    run.status = RunStatus.COMPLETED
    main._finalize_run(run, _Record(), "db-id-9", "r9")
    db.expire_all()
    row = db.query(Run).filter(Run.id == "db-id-9").one()
    assert row.status == "failed" and row.result_summary == {"status_message": run_sweep.MESSAGE, "interrupted": True}
    assert audited == []                                                             # and no end is recorded for it


def test_a_run_with_no_row_of_this_process_writes_nothing(tmp_path, monkeypatch):
    import backend.main as main
    from backend.db.models import Run
    make, audited = _runs_table(tmp_path, monkeypatch)
    db = make()
    db.add(Run(id="another", org_id="org1", status="running", owner="another-task#p"))
    db.commit()
    run = _run()
    run.status = RunStatus.COMPLETED
    main._finalize_run(run, _Record(), "another", "r9")                             # not this process's run
    main._finalize_run(run, _Record(), "no-such-row", "r9")
    db.expire_all()
    assert db.query(Run).filter(Run.id == "another").one().status == "running" and audited == []


# --- the actual caller finally: persistence must survive a CANCELLED or raising
#     teardown (REQ-485: asyncio.CancelledError is a BaseException) ---

def test_teardown_finalize_persists_when_driver_stop_is_cancelled(tmp_path, monkeypatch):
    import backend.main as main
    import backend.traces as traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(main, "push_run_event", lambda rid: None)

    class _CancellingDriver:
        async def stop(self):
            raise asyncio.CancelledError()

    class _Rec:
        def finalize(self):
            pass

    run = _run()
    run.status = RunStatus.RUNNING

    async def _drive():
        await main._teardown_and_finalize(run, _CancellingDriver(), _Rec(), None, "rC")

    # the cancellation must still propagate (the task IS being cancelled)...
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_drive())
    # ...but persistence ran anyway: the run is FAILED and the trace is written
    assert run.status == RunStatus.FAILED
    files = list(tmp_path.glob("traces_*.jsonl"))
    assert files and '"status": "failed"' in files[0].read_text()


def test_teardown_finalize_persists_when_driver_stop_raises(tmp_path, monkeypatch):
    import backend.main as main
    import backend.traces as traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(main, "push_run_event", lambda rid: None)

    class _FailingDriver:
        login_reason = None
        walls = None

        async def stop(self):
            raise RuntimeError("stop boom")

    class _Rec:
        def finalize(self):
            pass

    run = _run()
    run.status = RunStatus.RUNNING
    # a regular teardown error is caught; no exception propagates, persistence runs
    asyncio.run(main._teardown_and_finalize(run, _FailingDriver(), _Rec(), None, "rE"))
    assert run.status == RunStatus.FAILED
    files = list(tmp_path.glob("traces_*.jsonl"))
    assert files and '"status": "failed"' in files[0].read_text()


def test_finalize_run_persists_when_a_step_raises_baseexception(tmp_path, monkeypatch):
    # REQ-485: a sync step raising a BaseException (e.g. record.finalize
    # -> KeyboardInterrupt/SystemExit) must still run the remaining persistence,
    # then re-raise so the fatal signal is not swallowed.
    import backend.main as main
    import backend.traces as traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(main, "push_run_event", lambda rid: None)

    class _BaseRaisingRecord:
        def finalize(self, narrative_pending=False):   # as the record's own finalize is called since REQ-573
            raise KeyboardInterrupt("boom")  # a BaseException, NOT an Exception

    run = _run()
    run.status = RunStatus.RUNNING
    run.ensure_terminal()
    with pytest.raises(KeyboardInterrupt):
        main._finalize_run(run, _BaseRaisingRecord(), None, "rB")
    # despite the BaseException in the first step, the trace was still persisted
    files = list(tmp_path.glob("traces_*.jsonl"))
    assert files and '"status": "failed"' in files[0].read_text()


def test_teardown_finalize_preserves_completed_run(tmp_path, monkeypatch):
    # happy path (REQ-485): a COMPLETED run passes through unchanged.
    import backend.main as main
    import backend.traces as traces
    monkeypatch.setattr(traces, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(main, "push_run_event", lambda rid: None)

    class _OKDriver:
        login_reason = None
        walls = None

        async def stop(self):
            pass

    class _Rec:
        def finalize(self):
            pass

    run = _run()
    run.status = RunStatus.COMPLETED
    run.status_message = "All steps passed"
    asyncio.run(main._teardown_and_finalize(run, _OKDriver(), _Rec(), None, "rOK"))
    assert run.status == RunStatus.COMPLETED          # not altered by finalize
    assert run.status_message == "All steps passed"   # not altered
    files = list(tmp_path.glob("traces_*.jsonl"))
    assert files and '"status": "completed"' in files[0].read_text()


def test_finalize_run_later_step_baseexception_still_runs_remaining(monkeypatch):
    # REQ-485: a BaseException in a LATER step (save_trace) must not skip the
    # subsequent db_mirror step.
    import backend.main as main
    mirrored = []
    monkeypatch.setattr(main, "push_run_event", lambda rid: None)

    def _boom_save(_d):
        raise SystemExit("save boom")

    monkeypatch.setattr(main, "save_trace", _boom_save)
    monkeypatch.setattr(main, "_mirror_run_status_to_db",
                        lambda run, dbid: mirrored.append(run.status.value))

    class _Rec:
        def finalize(self):
            pass

    run = _run()
    run.status = RunStatus.RUNNING
    run.ensure_terminal()
    with pytest.raises(SystemExit):
        main._finalize_run(run, _Rec(), "dbid", "r")
    assert mirrored == ["failed"]  # the later step ran despite save_trace's fatal


def test_finalize_run_multiple_fatal_signals_grouped(monkeypatch):
    import backend.main as main

    def _boom_push(_rid):
        raise SystemExit("push boom")

    def _boom_save(_d):
        raise KeyboardInterrupt("save boom")

    monkeypatch.setattr(main, "push_run_event", _boom_push)
    monkeypatch.setattr(main, "save_trace", _boom_save)
    monkeypatch.setattr(main, "_mirror_run_status_to_db", lambda run, dbid: None)

    class _Rec:
        def finalize(self):
            pass

    run = _run()
    run.status = RunStatus.RUNNING
    run.ensure_terminal()
    with pytest.raises(BaseExceptionGroup) as ei:
        main._finalize_run(run, _Rec(), None, "r")
    kinds = {type(e) for e in ei.value.exceptions}
    assert SystemExit in kinds and KeyboardInterrupt in kinds  # BOTH surfaced, not just one


def test_teardown_finalize_groups_cancellation_and_persistence_fatal(monkeypatch):
    # both a teardown cancellation AND a persistence fatal are surfaced (neither swallowed)
    import backend.main as main

    def _boom_save(_d):
        raise SystemExit("save boom")

    monkeypatch.setattr(main, "save_trace", _boom_save)
    monkeypatch.setattr(main, "push_run_event", lambda rid: None)
    monkeypatch.setattr(main, "_mirror_run_status_to_db", lambda run, dbid: None)

    class _CancellingDriver:
        async def stop(self):
            raise asyncio.CancelledError()

    class _Rec:
        def finalize(self):
            pass

    run = _run()
    run.status = RunStatus.RUNNING

    async def _drive():
        await main._teardown_and_finalize(run, _CancellingDriver(), _Rec(), None, "r")

    with pytest.raises(BaseExceptionGroup) as ei:
        asyncio.run(_drive())
    kinds = {type(e) for e in ei.value.exceptions}
    assert asyncio.CancelledError in kinds and SystemExit in kinds


# --- consumer behavior (AC#4): shared terminal predicate + active-run eviction ---

def test_run_status_is_terminal_recognizes_failed():
    from backend.orchestrator import run_status_is_terminal, TERMINAL_STATUS_VALUES
    assert run_status_is_terminal("failed")     # the SSE done-checks + trace guard use this
    assert run_status_is_terminal("completed")
    assert run_status_is_terminal("aborted")
    assert not run_status_is_terminal("running")
    assert not run_status_is_terminal("pending")
    assert "failed" in TERMINAL_STATUS_VALUES


def test_failed_run_is_evicted_when_active_runs_full():
    from backend import orchestrator as orch
    saved = dict(orch.active_runs)
    orch.active_runs.clear()
    try:
        for i in range(orch.MAX_ACTIVE_RUNS):
            r = ExecutionRun(f"r{i}", "s", [])
            r.status = RunStatus.FAILED   # a crashed run must not pin an active-runs slot
            orch.active_runs[r.run_id] = r
        assert len(orch.active_runs) == orch.MAX_ACTIVE_RUNS
        orch._evict_terminal_runs_if_full()
        assert len(orch.active_runs) < orch.MAX_ACTIVE_RUNS  # FAILED runs were evicted
    finally:
        orch.active_runs.clear()
        orch.active_runs.update(saved)


def test_run_status_is_terminal_accepts_enum_member():
    # REQ-485: passing the enum (not .value) must NOT silently read as non-terminal
    from backend.orchestrator import run_status_is_terminal
    assert run_status_is_terminal(RunStatus.FAILED)
    assert run_status_is_terminal(RunStatus.COMPLETED)
    assert run_status_is_terminal(RunStatus.ABORTED)
    assert not run_status_is_terminal(RunStatus.RUNNING)


def test_sse_stream_stops_immediately_when_run_already_failed():
    # REQ-485: drive the extracted SSE generator directly (no httpx / live server)
    import backend.main as main
    from backend import orchestrator as orch
    run = ExecutionRun("sse1", "s", [])
    run.status = RunStatus.FAILED
    orch.active_runs["sse1"] = run
    try:
        async def _collect():
            return [chunk async for chunk in main._run_event_stream("sse1")]
        chunks = asyncio.run(_collect())
        assert len(chunks) == 1                       # snapshot only — terminal, no subscribe
        assert '"status": "failed"' in chunks[0]
    finally:
        orch.active_runs.pop("sse1", None)


def test_sse_stream_breaks_when_event_status_becomes_failed():
    import backend.main as main
    from backend import orchestrator as orch
    run = ExecutionRun("sse2", "s", [])
    run.status = RunStatus.RUNNING
    orch.active_runs["sse2"] = run
    try:
        async def _collect():
            q = asyncio.Queue()
            q.put_nowait({"status": "failed"})        # a terminal event arrives
            main._run_event_queues["sse2"] = q
            return [chunk async for chunk in main._run_event_stream("sse2")]
        chunks = asyncio.run(_collect())
        assert len(chunks) == 2                        # running snapshot + failed event, then STOP
        assert '"status": "running"' in chunks[0]
        assert '"status": "failed"' in chunks[1]
    finally:
        orch.active_runs.pop("sse2", None)
        main._run_event_queues.pop("sse2", None)


def test_teardown_finalize_flattens_nested_group_with_cancellation(monkeypatch):
    # REQ-485 (edge): a teardown CANCELLATION intersecting a MULTI-fatal
    # persistence group must produce ONE FLAT group carrying every signal — the
    # nested persistence group is flattened, nothing swallowed.
    import backend.main as main

    def _boom_push(_rid):
        raise SystemExit("push boom")

    def _boom_save(_d):
        raise KeyboardInterrupt("save boom")

    monkeypatch.setattr(main, "push_run_event", _boom_push)   # persistence fatal #1
    monkeypatch.setattr(main, "save_trace", _boom_save)       # persistence fatal #2
    monkeypatch.setattr(main, "_mirror_run_status_to_db", lambda run, dbid: None)

    class _CancellingDriver:
        async def stop(self):
            raise asyncio.CancelledError()                    # teardown fatal

    class _Rec:
        def finalize(self):
            pass

    run = _run()
    run.status = RunStatus.RUNNING

    async def _drive():
        await main._teardown_and_finalize(run, _CancellingDriver(), _Rec(), None, "r")

    with pytest.raises(BaseExceptionGroup) as ei:
        asyncio.run(_drive())
    kinds = {type(e) for e in ei.value.exceptions}
    assert asyncio.CancelledError in kinds and SystemExit in kinds and KeyboardInterrupt in kinds
    # flattened — no nested group left inside
    assert not any(isinstance(e, BaseExceptionGroup) for e in ei.value.exceptions)
