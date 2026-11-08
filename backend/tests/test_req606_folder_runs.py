"""REQ-606: actual route/start_run/evidence path, with only browser and model work replaced."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from backend import main, demo, folder_runs, execution_slots, headless_driver, auth_local, db, folders
from backend.orchestrator import StepResult, StepStatus, RunStatus
from backend.db.models import TestCase as Case, Run, RunStep, TestFolder as Folder, User
from backend.tests.test_req606_folders import environment, create  # noqa: F401 - shared fixture

PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


@pytest.fixture
def engine(environment, monkeypatch):
    from backend import evidence, compiler
    events = []
    monkeypatch.setenv("HEADLESS_ENABLED", "true")
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "false")
    monkeypatch.setattr(execution_slots, "_holder", None)
    monkeypatch.setattr(headless_driver, "RESERVED", set())
    monkeypatch.setattr(folder_runs, "RUNS", {})
    monkeypatch.setattr(folder_runs, "TASKS", set())
    monkeypatch.setattr(folder_runs, "POLL_SECONDS", 0.001)
    records, runs = {}, {}
    monkeypatch.setattr(main, "active_evidence", records)
    monkeypatch.setattr(evidence, "active_evidence", records)
    monkeypatch.setattr(main, "active_runs", runs)
    monkeypatch.setattr(folder_runs, "active_runs", runs)
    monkeypatch.setattr(compiler, "compile_steps", lambda steps: [
        {**s, "step_number": i, "action_type": "verify", "intent": s.get("description", "check"),
         "user_text": s.get("description", "check")} for i, s in enumerate(steps, 1)])
    class Driver:
        def __init__(self, run_id):
            self.run_id, self.queue = run_id, asyncio.Queue()
            self.login_reason, self.walls = None, []
            headless_driver.RESERVED.add(self)
        async def start(self):
            events.append(("start", self.run_id))
        async def stop(self):
            events.append(("teardown", self.run_id))
            await asyncio.sleep(0)
            headless_driver.RESERVED.discard(self)
        async def ws_send(self, message):
            pass
        def describe(self):
            return "Fixture browser"
    monkeypatch.setattr(headless_driver, "HeadlessDriver", Driver)
    async def execute(run, send, queue, on_step_complete):
        runs[run.run_id] = run
        events.append(("execute", run.run_id))
        for i, step in enumerate(run.steps, 1):
            result = StepResult(i)
            result.status = StepStatus.FAILED if run.title == "First" else StepStatus.PASSED
            result.started_at, result.finished_at = 1.0, 2.0
            result.result_data = {"status": result.status.value, "step_summary": "Observed",
                "verification_method": "vision_confirmed",
                "evidence": {"before_screenshot": PNG, "after_screenshot": PNG,
                             "before_at": 1.0, "after_at": 2.0, "capture_semantics": 2,
                             "actions": 1, "actions_done": []}}
            run.results.append(result)
            on_step_complete(step, result)
        run.status = RunStatus.ABORTED if run.title == "First" else RunStatus.COMPLETED
    monkeypatch.setattr(main, "agent_execute_run", execute)
    # A real user row is needed by start_run's run/audit foreign keys.
    session = next(db.get_db())
    session.add(User(id="u", org_id="o1", email="runner@example.test", name="Runner"))
    case = session.query(Case).filter_by(id="c2").one()
    case.steps = [{"description": "Second instruction"}]
    session.commit(); session.close()
    return environment, events, records, runs


async def run_to_end(app, folder, auth="one"):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/folders/"+folder+"/run", headers={"Authorization": auth}, json={})
        assert response.status_code == 200, response.text
        rid = response.json()["id"]
        await asyncio.gather(*list(folder_runs.TASKS))
        result = await client.get("/folder-runs/"+rid, headers={"Authorization": auth})
        other = await client.get("/folder-runs/"+rid, headers={"Authorization": "two"})
        assert other.status_code in (401, 404)
        return result.json()


def test_recursive_runs_continue_after_failure_and_keep_each_cases_evidence(engine):
    client, events, records, runs = engine
    root, child = create(client, "Root"), None
    child = create(client, "Child", root)
    client.put("/test-cases/c1/folder", json={"folder_id": root})
    client.put("/test-cases/c2/folder", json={"folder_id": child})
    result = asyncio.run(run_to_end(main.app, root))
    assert result["status"] == "completed"
    assert [c["status"] for c in result["cases"]] == ["failed", "passed"]
    ids = [c["run_id"] for c in result["cases"]]
    assert events == [(kind, rid) for rid in ids for kind in ("start", "execute", "teardown")]
    assert not headless_driver.RESERVED and execution_slots._holder is None
    session = next(db.get_db())
    try:
        rows = [session.query(Run).filter_by(id=rid).one() for rid in ids]
        assert [(r.org_id, r.app_id, r.test_case_id, r.triggered_by) for r in rows] == [
            ("o1", "a1", "c1", "u"), ("o1", "a2", "c2", "u")]
        assert session.query(RunStep).filter(RunStep.run_id.in_(ids)).count() == 2
        for rid, instruction in zip(ids, ["Keep me", "Second instruction"]):
            record = records[rid]
            assert record.initiated_by == "test@example.test"
            assert len(record.steps) == 1 and record.steps[0].user_text == instruction
            assert record.steps[0].before_screenshot == PNG and record.steps[0].after_screenshot == PNG
            assert record.steps[0].screenshot_hashes["before"]
            assert record.finished_at and record.config_id and record.browser == "Fixture browser"
    finally:
        session.close()


def test_snapshot_edits_deletions_and_stop_are_explicit(engine, monkeypatch):
    client, _events, _records, _runs = engine
    root = create(client, "Snapshot")
    client.put("/test-cases/c1/folder", json={"folder_id": root})
    client.put("/test-cases/c2/folder", json={"folder_id": root})
    session = next(db.get_db())
    session.add(Case(id="deleted", org_id="o1", app_id="a1", folder_id=root, title="Third", steps=[]))
    session.commit()
    selected = folders.snapshot(session, "o1", root)
    session.query(Case).filter_by(id="c2").one().version = 2
    session.delete(session.query(Case).filter_by(id="deleted").one())
    session.commit(); session.close()
    async def go():
        out = folder_runs.start(root, SimpleNamespace(org_id="o1", role="admin"), selected, "one")
        await asyncio.gather(*list(folder_runs.TASKS))
        return folder_runs.view(out["id"], "o1")
    result = asyncio.run(go())
    assert [c["status"] for c in result["cases"]] == ["failed", "not_run", "not_run"]
    assert "changed" in result["cases"][1]["reason"] and "deleted" in result["cases"][2]["reason"]
    async def stopped():
        out = folder_runs.start(root, SimpleNamespace(org_id="o1", role="admin"), selected, "one")
        folder_runs.stop(out["id"], "o1")
        await asyncio.gather(*list(folder_runs.TASKS))
        return folder_runs.view(out["id"], "o1")
    assert all(c["status"] == "not_run" for c in asyncio.run(stopped())["cases"])


def test_demo_folder_caps_apply_per_case_across_visitors(engine, monkeypatch):
    _client, _events, _records, _runs = engine
    session = next(db.get_db())
    org, user, apps = demo.seed_demo(session)
    uid, oid, aid = user.id, org.id, apps[0].id
    root = Folder(org_id=oid, name="Cap fixture")
    session.add(root); session.flush()
    fid = root.id
    for i in range(4):
        session.add(Case(org_id=oid, app_id=aid, folder_id=fid, title="Case "+str(i),
                         source="demo", steps=demo.parsed_steps(demo.APPS[0]["script"])))
    # Two earlier visitors have already used two of the three hourly runs.
    session.add_all([Run(org_id=oid, app_id=aid, status="completed"), Run(org_id=oid, app_id=aid, status="completed")])
    session.commit()
    prepared = [{**s, "action_type": "verify", "intent": s["description"]}
                for s in demo.parsed_steps(demo.APPS[0]["script"])]
    demo.store_prepared(session, aid, demo.APPS[0]["script"], prepared)
    session.close()
    from backend import demo_visitors
    auth = "Bearer " + auth_local.create_access_token(uid, oid, demo.EMAIL, "demo", extra={"visitor": demo_visitors.register()})
    def current(header):
        if header != auth:
            raise HTTPException(401, "Sign in")
        return SimpleNamespace(id=uid, org_id=oid, role="demo", email=demo.EMAIL)
    from fastapi import HTTPException
    monkeypatch.setattr(auth_local, "get_current_user", current)
    monkeypatch.setattr(demo, "compile_script", lambda _: pytest.fail("prepared fixture must not call a model"))
    result = asyncio.run(run_to_end(demo.mount(main.app), fid, auth))
    assert [c["status"] for c in result["cases"]] == ["passed", "not_run", "not_run", "not_run"]
    assert all("at most 3" in c["reason"] for c in result["cases"][1:])
    session = next(db.get_db())
    try:
        assert session.query(Run).filter_by(org_id=oid).count() == 3
    finally:
        session.close()


def test_edit_during_preparation_is_explicit_and_starts_no_browser(engine, monkeypatch):
    client, events, _records, _runs = engine
    root = create(client, "Preparing")
    client.put("/test-cases/c1/folder", json={"folder_id": root})
    from backend import compiler
    def changing_compile(steps):
        session = next(db.get_db())
        session.query(Case).filter_by(id="c1").one().version = 2
        session.commit(); session.close()
        return [{"step_number": 1, "intent": "Old snapshot"}]
    monkeypatch.setattr(compiler, "compile_steps", changing_compile)
    result = asyncio.run(run_to_end(main.app, root))
    assert result["cases"][0]["status"] == "not_run"
    assert "changed" in result["cases"][0]["reason"]
    assert events == []


def test_stop_during_preparation_never_starts_a_browser(engine, monkeypatch):
    client, events, _records, _runs = engine
    root = create(client, "Stop preparation")
    client.put("/test-cases/c1/folder", json={"folder_id": root})
    from backend import compiler
    def stop_while_compiling(steps):
        for job in folder_runs.RUNS.values():
            job["stop_requested"] = True
        return [{"step_number": 1, "intent": "Prepared but stopped"}]
    monkeypatch.setattr(compiler, "compile_steps", stop_while_compiling)
    result = asyncio.run(run_to_end(main.app, root))
    assert result["cases"][0]["status"] == "not_run"
    assert "Stopped" in result["cases"][0]["reason"]
    assert events == [] and execution_slots._holder is None


def test_finished_folder_handles_follow_existing_run_registry_capacity(engine, monkeypatch):
    client, _events, _records, _runs = engine
    root = create(client, "Empty")
    monkeypatch.setattr(folder_runs, "MAX_ACTIVE_RUNS", 2)
    async def go():
        ids = []
        for _ in range(3):
            result = folder_runs.start(root, SimpleNamespace(org_id="o1", role="admin"), [], "one")
            ids.append(result["id"])
            await asyncio.gather(*list(folder_runs.TASKS))
        assert len(folder_runs.RUNS) == 2 and ids[0] not in folder_runs.RUNS
        assert all(folder_runs.view(rid, "o1")["status"] == "completed" for rid in ids[1:])
    asyncio.run(go())
