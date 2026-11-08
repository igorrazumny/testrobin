"""REQ-606: sequential recursive folder runs through the normal single-case path.

Selections/results are process-local like active_runs. Each child has its own normal
database row, step evidence and report. Durable folder history/combined reports are
not part of this requirement.
"""
import asyncio
from collections import Counter
from copy import deepcopy
import json
import time
import uuid

from fastapi import HTTPException
from backend import execution_slots
from backend.orchestrator import active_runs, run_status_is_terminal, MAX_ACTIVE_RUNS

RUNS = {}
TASKS = set()
POLL_SECONDS = 0.2


class NotRun(Exception):
    pass


def script_text(case):
    return "\n".join(str(s.get("description") or s.get("user_text") or s.get("intent") or "")
                     for s in case["steps"]).strip()


def current_problem(case, org_id):
    from backend.db import get_db
    from backend.db.models import TestCase, Application
    db = next(get_db())
    try:
        current = db.query(TestCase).filter_by(id=case["id"], org_id=org_id).first()
        if current is None:
            return "The test case was deleted after this suite execution started."
        for key in ("app_id", "title", "version", "steps", "compiled_actions"):
            if (getattr(current, key) or [] if key == "steps" else getattr(current, key)) != case.get(key):
                return "The test case changed after this suite execution started; run its new version separately."
        if case["app_id"]:
            app = db.query(Application).filter_by(id=case["app_id"], org_id=org_id, is_active=True).first()
            if app is None:
                return "The application's record is no longer available."
            if (app.url or "") != case["application_url"]:
                return "The application's URL changed after this suite execution started."
    finally:
        db.close()


def _response_error(response):
    if isinstance(response, dict):
        return response.get("error") or "TestRobin could not start this case."
    try:
        body = json.loads(response.body)
        return body.get("error") or body.get("detail") or "TestRobin refused this case."
    except (AttributeError, ValueError):
        return "TestRobin could not start this case."


async def start_child(case, authorization, headless, session_id, stopped=lambda: False):
    from backend import main, demo
    from backend.auth_local import get_current_user
    from backend.compiler import compile_steps
    user = get_current_user(authorization)
    if user.org_id != case["org_id"]:
        raise NotRun("The login no longer belongs to this test case's organization.")
    text = script_text(case)
    payload = {"session_id": session_id or "folder-" + uuid.uuid4().hex,
               "app_id": case["app_id"] or "", "app_url": case["application_url"],
               "test_case_id": case["id"], "title": case["title"], "source_file": "folder",
               "script_text": text, "headless": headless}
    if user.role == "demo":
        if not headless or case["source"] != "demo":
            raise NotRun(demo.ONLY_PREFILLED)
        # Same lock and policies as public demo compile/start: every child is capped.
        async with demo.operation_lock():
            if stopped():
                raise NotRun("Stopped by the user.")
            prepared = await demo.prepare(json.dumps({"text": text}).encode())
            if prepared.status_code != 200:
                raise NotRun(_response_error(prepared))
            refusal, body = await demo.decide(json.dumps(payload).encode())
            if refusal is not None:
                raise NotRun(_response_error(refusal))
            if stopped():
                raise NotRun("Stopped by the user.")
            problem = current_problem(case, user.org_id)
            if problem:
                raise NotRun(problem)
            trusted = json.loads(body)
            trusted["test_case_id"] = case["id"]  # trusted DB selection, not a visitor's field
            trusted["source_file"] = "folder"
            out = await main.start_run(main.StartRunRequest(**trusted), authorization=authorization)
    else:
        payload["steps"] = case["compiled_actions"] or await asyncio.to_thread(compile_steps, case["steps"])
        if stopped():
            raise NotRun("Stopped by the user.")
        problem = current_problem(case, user.org_id)
        if problem:
            raise NotRun(problem)
        out = await main.start_run(main.StartRunRequest(**payload), authorization=authorization)
    if not isinstance(out, dict) or not out.get("run_id"):
        raise NotRun(_response_error(out))
    if user.role == "demo":  # REQ-612: a suite's runs belong to the visitor who started it
        from backend import demo_visitors
        demo_visitors.add_run((demo.demo_claims(authorization) or {}).get("visitor"), out["run_id"])
    return out["run_id"]


async def await_child(run_id, job):
    from backend.evidence import active_evidence
    from backend.report import outcome, counts
    while True:
        run = active_runs.get(run_id)
        if job["stop_requested"] and run is not None:
            run.abort_requested = True
        record = active_evidence.get(run_id)
        if record is None:
            return {"status": "error", "reason": "The child's evidence record is unavailable."}
        # finished_at is set after driver teardown and the normal per-step callback.
        if record.finished_at is not None:
            status = {"PASSED": "passed", "FAILED": "failed", "EXECUTION ERROR": "error",
                      "INCONCLUSIVE": "inconclusive"}[outcome(record)]
            if run is not None and (getattr(run.status, "value", run.status) == "failed"
                                    or len(record.steps) != len(run.steps)):
                status = "error"
            return {"status": status, "counts": counts(record),
                    "reason": getattr(run, "status_message", "") or ""}
        await asyncio.sleep(POLL_SECONDS)


async def _execute(job, cases, authorization, headless, session_id, lease):
    try:
        with execution_slots.activate(lease):
            job["status"] = "running"
            for case, result in zip(cases, job["cases"]):
                if job["stop_requested"]:
                    result.update(status="not_run", reason="Stopped by the user.")
                    continue
                try:
                    problem = current_problem(case, job["org_id"])
                    if problem:
                        raise NotRun(problem)
                    result["status"] = "running"
                    child = await start_child(case, authorization, headless, session_id,
                                              stopped=lambda: job["stop_requested"])
                    result["run_id"] = child
                    result.update(await await_child(child, job))
                except NotRun as exc:
                    result.update(status="not_run", reason=str(exc))
                except Exception as exc:
                    result.update(status="error", reason=str(exc))
            job["status"] = "completed"
    finally:
        for result in job["cases"]:
            if result["status"] in ("pending", "running"):
                result.update(status="not_run", reason="The suite execution was interrupted.")
        job["status"] = "completed"
        job["finished_at"] = time.time()
        execution_slots.release(lease)


def start(folder_id, user, cases, authorization, headless=True, session_id=""):
    if user.role == "demo" and not headless:
        raise HTTPException(403, "The live demo runs only in TestRobin's browser.")
    if not headless and (execution_slots.session_busy(session_id) or
            any(r.session_id == session_id and not run_status_is_terminal(r.status)
                for r in list(active_runs.values()))):
        raise HTTPException(409, "This browser session is already running a test.")
    try:
        lease = execution_slots.acquire()
    except execution_slots.Busy as exc:
        raise HTTPException(409, str(exc)) from None
    run_id = str(uuid.uuid4())
    job = {"id": run_id, "folder_id": folder_id, "org_id": user.org_id,
           "status": "pending", "started_at": time.time(), "finished_at": None,
           "stop_requested": False, "cases": [
               {"id": c["id"], "title": c["title"], "app_id": c["app_id"],
                "application_name": c["application_name"], "version": c["version"],
                "status": "pending", "run_id": None, "reason": ""} for c in cases]}
    # Match the existing run registry's memory policy; never retire an active folder run.
    for old_id, old in list(RUNS.items()):
        if len(RUNS) < MAX_ACTIVE_RUNS:
            break
        if old["status"] == "completed":
            RUNS.pop(old_id, None)
    RUNS[run_id] = job
    try:
        task = asyncio.create_task(_execute(job, deepcopy(cases), authorization, headless, session_id, lease))
    except BaseException:
        RUNS.pop(run_id, None)
        execution_slots.release(lease)
        raise
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return view(run_id, user.org_id)


def view(run_id, org_id):
    job = RUNS.get(run_id)
    if job is None or job["org_id"] != org_id:
        raise HTTPException(404, "Folder run not found")
    answer = deepcopy(job)
    answer["summary"] = dict(Counter(c["status"] for c in answer["cases"]))
    return answer


def stop(run_id, org_id):
    view(run_id, org_id)
    RUNS[run_id]["stop_requested"] = True
    return {"stopping": True}
