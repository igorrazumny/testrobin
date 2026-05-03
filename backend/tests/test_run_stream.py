"""Tests for REQ-040: server-sent events for run state."""

from fastapi.testclient import TestClient

from backend.main import app, _run_event_queues, push_run_event
from backend.orchestrator import ExecutionRun, RunStatus, active_runs


def _setup_run(run_id="r-sse-1"):
    """Create a fresh run in active_runs and return cleanup callable."""
    saved = dict(active_runs)
    saved_q = dict(_run_event_queues)
    active_runs.clear()
    _run_event_queues.clear()
    run = ExecutionRun(run_id, "s1", [{"step_number": 1}, {"step_number": 2}], org_id="dev-org")
    active_runs[run_id] = run

    def cleanup():
        active_runs.clear()
        active_runs.update(saved)
        _run_event_queues.clear()
        _run_event_queues.update(saved_q)

    return run, cleanup


def test_req040_stream_returns_event_stream_content_type():
    """REQ-040: /runs/{id}/stream MUST return Content-Type text/event-stream."""
    run, cleanup = _setup_run()
    run.status = RunStatus.COMPLETED  # terminal so the generator returns immediately
    try:
        client = TestClient(app)
        with client.stream("GET", f"/runs/{run.run_id}/stream") as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
    finally:
        cleanup()


def test_req040_stream_first_event_is_snapshot():
    """REQ-040: the first event MUST contain run.to_dict() snapshot."""
    import json

    run, cleanup = _setup_run()
    run.status = RunStatus.COMPLETED  # close immediately after first snapshot
    try:
        client = TestClient(app)
        with client.stream("GET", f"/runs/{run.run_id}/stream") as r:
            chunks = list(r.iter_lines())
        # Find the first 'data:' line
        data_lines = [c for c in chunks if c.startswith("data:")]
        assert data_lines, f"no data event found; got chunks {chunks!r}"
        payload = json.loads(data_lines[0][len("data:"):].strip())
        assert payload.get("status") == "completed"
        assert payload.get("run_id") == run.run_id
    finally:
        cleanup()


def test_req040_stream_unknown_run_returns_error_event():
    """REQ-040: requesting an unknown run id emits an error event then closes."""
    saved = dict(active_runs)
    saved_q = dict(_run_event_queues)
    active_runs.clear()
    _run_event_queues.clear()
    try:
        client = TestClient(app)
        with client.stream("GET", "/runs/does-not-exist/stream") as r:
            chunks = list(r.iter_lines())
        # Should contain an event: error followed by data: {...}
        assert any(c.startswith("event: error") for c in chunks)
    finally:
        active_runs.update(saved)
        _run_event_queues.update(saved_q)


def test_req040_push_run_event_is_noop_when_no_subscribers():
    """REQ-040: push_run_event with no subscribers is a no-op (lazy queues)."""
    run, cleanup = _setup_run()
    try:
        # No SSE client connected; queue dict is empty after _setup_run.
        assert run.run_id not in _run_event_queues
        # Calling push should not raise and should not allocate a queue.
        push_run_event(run.run_id)
        assert run.run_id not in _run_event_queues
    finally:
        cleanup()


def test_req040_push_run_event_emits_to_existing_queue():
    """REQ-040: push_run_event puts run.to_dict() onto an existing queue."""
    import asyncio

    run, cleanup = _setup_run()
    try:
        q = asyncio.Queue()
        _run_event_queues[run.run_id] = q
        push_run_event(run.run_id)
        # Item should be on the queue
        assert q.qsize() == 1
        item = q.get_nowait()
        assert item["run_id"] == run.run_id
    finally:
        cleanup()


def test_req040_push_run_event_unknown_id_is_noop():
    """REQ-040: push_run_event with a queue but missing run is a no-op (defensive)."""
    import asyncio

    saved = dict(active_runs)
    saved_q = dict(_run_event_queues)
    active_runs.clear()
    _run_event_queues.clear()
    try:
        _run_event_queues["ghost-run"] = asyncio.Queue()
        push_run_event("ghost-run")
        assert _run_event_queues["ghost-run"].qsize() == 0
    finally:
        active_runs.update(saved)
        _run_event_queues.update(saved_q)
