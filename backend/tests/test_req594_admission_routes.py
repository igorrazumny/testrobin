"""REQ-594 clause 11, step 6 part 4 (a): the gate through the REAL start routes (TC-REQ-594-78). The cases are
A folder run's next child and an agent's prepared run reach
main.start_run under the lease they already hold, and must go on when the gate closes meanwhile; a start that is new
is refused before any evidence, row or task exists.
"""
import asyncio
import json
from collections import Counter

import pytest

from backend import agent_runs, db, folder_runs, folders, headless_driver, main, run_sweep
from backend import execution_slots as slots
from backend.tests.test_req481_hooks import USER, ended, engine, store, worker  # noqa: F401


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for name, value in (("_closed", False), ("_gate_seq", None), ("_gate_error", None), ("_holder", None), ("_tasks", set()), ("_sessions", Counter())):
        monkeypatch.setattr(slots, name, value)
    monkeypatch.setattr(slots, "_activity", lambda: None)
    monkeypatch.setattr(headless_driver, "RESERVED", set())
    monkeypatch.setattr(db, "use_db", lambda: False)
    monkeypatch.setattr(main, "active_evidence", {})
    monkeypatch.setattr(main, "save_trace", lambda *a, **k: None)
    monkeypatch.setattr(folders, "validate_case_start", lambda *a, **k: None)
    monkeypatch.setattr(folder_runs, "current_problem", lambda *a, **k: None)
    monkeypatch.setattr(USER, "role", "member", raising=False)

    async def named():
        return None
    monkeypatch.setattr(run_sweep, "refusal", named)


def test_a_folder_runs_next_child_starts_through_the_real_route_after_the_gate_closed(worker, store, engine):  # noqa: F811
    case = {"id": "case", "org_id": USER.org_id, "app_id": "", "application_url": "", "title": "Next admitted child", "source": "user",
            "steps": [{"description": "Check"}], "compiled_actions": [{"step_number": 1, "intent": "check"}]}

    async def scenario():
        lease = slots.acquire()
        try:
            with slots.activate(lease):
                slots.set_gate(True, 1)
                child = await folder_runs.start_child(case, "token", True, "")
                assert isinstance(child, str)
            await ended()
        finally:
            slots.release(lease)
    asyncio.run(scenario())


def test_an_agents_prepared_run_is_handed_to_the_real_route_after_the_gate_closed(worker, store, engine):  # noqa: F811
    async def handoff(steps, title, text, authorization, source):
        assert slots.held() and slots._current.get() is slots._holder
        slots.set_gate(True, 1)
        result = await main.start_run(main.StartRunRequest(session_id="agent", headless=True, steps=steps, title=title, script_text=text), authorization=authorization)
        assert isinstance(result, dict) and result.get("run_id"), getattr(result, "body", result)
        return result["run_id"]
    backend = agent_runs.Backend(user=lambda: (USER.org_id, "token"), compile=lambda *a: [{"step_number": 1, "intent": "check"}],
                                 start=handoff, runs={}, evidence={}, reserved=lambda: False)

    async def scenario():
        result = await agent_runs.Runner(backend).start("Check", "admitted", "mcp")
        assert result[0]
        await ended()
    asyncio.run(scenario())


def test_a_new_start_is_refused_before_any_evidence_row_or_task(worker, store, engine):  # noqa: F811
    slots.set_gate(True, 1)
    result = asyncio.run(main.start_run(main.StartRunRequest(session_id="new", headless=True, steps=[{"intent": "check"}]), authorization="token"))
    assert result.status_code == 409 and json.loads(result.body) == {"error": slots.SLEEPING, "sleeping": True}
    assert not main.active_evidence and not slots.task_count() and not store.calls
