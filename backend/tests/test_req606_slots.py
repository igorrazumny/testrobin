"""REQ-606: shared admission covers preparation and the driver's teardown."""
import asyncio
from contextvars import Context

import pytest

from backend import execution_slots as slots, headless_driver
from backend.agent_runs import Backend, Runner, Refused


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(slots, "_holder", None)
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
