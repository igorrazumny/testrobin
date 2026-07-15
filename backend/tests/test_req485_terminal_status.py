"""REQ-485: a crashed/cancelled run must persist a terminal status, never "running".

`agent_execute_run` runs inside a bare try/finally with no top-level except, so an
unhandled exception (or a SIGTERM / asyncio cancellation) leaves `run.status ==
RUNNING`. The caller's finally then persists that, stranding the DB row as "running"
forever. `ExecutionRun.ensure_terminal()` coerces a still-live run to the FAILED
crash-terminal, leaving deliberate COMPLETED/ABORTED terminals (and any existing
status_message) untouched.
"""

from pathlib import Path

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
