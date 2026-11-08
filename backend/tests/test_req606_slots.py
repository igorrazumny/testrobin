"""REQ-606: shared admission covers preparation and the driver's teardown."""
import asyncio
from contextvars import Context

import pytest

from backend import execution_slots as slots, headless_driver
from backend.agent_runs import Backend, Runner, Refused


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(slots, "_holder", None)
    from collections import Counter
    monkeypatch.setattr(slots, "_sessions", Counter())
    monkeypatch.setattr(slots, "_tasks", set())
    monkeypatch.setattr(headless_driver, "RESERVED", set())


def test_reservation_is_exclusive_and_released_after_failure():
    with pytest.raises(RuntimeError, match="fixture"):
        with slots.reservation():
            assert not slots.blocked()
            assert Context().run(slots.blocked)
            with pytest.raises(slots.Busy):
                Context().run(slots.acquire)
            raise RuntimeError("fixture")
    with slots.reservation():
        assert not slots.blocked()


def test_driver_reservation_keeps_admission_closed_until_teardown():
    headless_driver.RESERVED.add("running")
    with pytest.raises(slots.Busy):
        slots.acquire()
    headless_driver.RESERVED.clear()
    lease = slots.acquire()
    slots.release(lease)


def test_agent_checks_shared_slot_before_compiling():
    called = []
    backend = Backend(user=lambda: ("org", "test login"),
                      compile=lambda *args: called.append("compile"),
                      start=lambda *args: None, runs={}, evidence={}, reserved=lambda: False)
    lease = slots.acquire()
    try:
        with pytest.raises(Refused):
            asyncio.run(Runner(backend).start("Open a page", "test", "mcp"))
        assert called == []
    finally:
        slots.release(lease)


def test_single_case_start_refuses_another_requests_preparation(monkeypatch):
    from types import SimpleNamespace
    from backend import main, auth_local
    monkeypatch.setattr(auth_local, "get_current_user", lambda _: SimpleNamespace(org_id="org", role="admin"))
    monkeypatch.setenv("HEADLESS_ENABLED", "true")
    lease = slots.acquire()
    try:
        out = asyncio.run(main.start_run(main.StartRunRequest(session_id="test", steps=[{"description": "Open"}],
                                                              headless=True), authorization="test login"))
        assert out.status_code == 409
    finally:
        slots.release(lease)


@pytest.mark.parametrize("kind", ["batch", "parallel"])
def test_legacy_entry_points_refuse_a_held_slot_without_dispatch(monkeypatch, kind):
    from types import SimpleNamespace
    from backend import main, db, browser_sessions, auth_local, folder_runs
    from backend.orchestrator import RunStatus
    from fastapi import HTTPException
    events = []
    class Socket:
        async def send_json(self, message):
            events.append(message["type"])
    class Session:
        def query(self, *args): return self
        def filter(self, *args): return self
        def all(self): return [SimpleNamespace(id="case", title="Case", compiled_actions=None, steps=[{"intent": "x"}])]
        def close(self): pass
    monkeypatch.setattr(main, "active_connections", {"session": Socket()})
    monkeypatch.setattr(main, "session_queues", {})
    monkeypatch.setattr(browser_sessions, "owned_by", lambda sid, org: org == "org")
    monkeypatch.setattr(auth_local, "get_current_user", lambda _: SimpleNamespace(org_id="org", id="u", email="u@example.test"))
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(main, "save_trace", lambda _: None)
    async def batch(run, sender, queue):
        await sender({"type": "fixture"})
        run.status = RunStatus.COMPLETED
    async def parallel(run, senders, queues):
        await senders["session"]({"type": "fixture"})
        run.status = RunStatus.COMPLETED
    monkeypatch.setattr(main, "execute_run", batch)
    monkeypatch.setattr(main, "execute_parallel_run", parallel)
    async def call():
        if kind == "batch":
            return await main.start_batch_run(main.BatchRunRequest(session_id="session", test_case_ids=["case"]),
                                              authorization="fixture")
        return await main.start_parallel_run(main.ParallelRunRequest(session_ids=["session"], steps=[{"intent": "x"}]),
                                             authorization="fixture")
    async def go():
        lease = slots.acquire()
        try:
            response = await call()
            assert response.status_code == 409
            await asyncio.sleep(0)
            assert events == []
        finally:
            slots.release(lease)
        response = await call()
        assert response["status"] == "started"  # unchanged outside a held folder slot
        assert slots.session_busy("session")   # visible before the execution task starts
        with pytest.raises(HTTPException) as err:
            folder_runs.start("folder", SimpleNamespace(org_id="org", role="admin"), [], "fixture",
                              headless=False, session_id="session")
        assert err.value.status_code == 409
        await asyncio.gather(*list(slots._tasks))
        await asyncio.sleep(0)
        assert events == (["batch_progress", "fixture", "batch_complete"] if kind == "batch" else ["fixture"])
        assert not slots.session_busy("session")
    asyncio.run(go())


def test_cancellation_before_a_session_task_starts_releases_admission():
    async def go():
        async def work():
            await asyncio.sleep(10)
        task = slots.spawn(work(), ["session"])
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert not slots.session_busy("session")
    asyncio.run(go())
