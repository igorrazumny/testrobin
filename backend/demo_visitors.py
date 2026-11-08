"""REQ-612: every live demo visitor is a separate, temporary sandbox.

The demo has one database user; a visitor is an entry in this process, named by a claim in the
visitor's login and by a private cookie (pictures and live streams load without a login header).
A visitor owns the runs and suite executions they started and nobody else can read them, with or
without a link. After IDLE seconds without activity, or at sign-out, everything of the visitor is
deleted. Nothing here survives a restart, and seed_demo removes what a stopped process left in the
database. Only what the REQ-598 caps count stays: the bare run rows of the last day.
"""
import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from weakref import WeakSet

logger = logging.getLogger("runrobin")

IDLE = 30 * 60
SWEEP_SECONDS = 60
COOKIE = "tr_demo"
VISITORS = {}   # visitor id -> {"last": seconds, "runs": set, "jobs": set}
RUN_OWNER = {}  # run id -> visitor id
_sweeping = WeakSet()


def reset():
    VISITORS.clear(); RUN_OWNER.clear()


def register(now=None):
    visitor = uuid.uuid4().hex
    VISITORS[visitor] = {"last": time.time() if now is None else now, "runs": set(), "jobs": set()}
    return visitor


def known(visitor):
    return visitor in VISITORS


def touch(visitor, now=None):
    if visitor in VISITORS:
        VISITORS[visitor]["last"] = time.time() if now is None else now


def add_run(visitor, run_id):
    if visitor in VISITORS:
        VISITORS[visitor]["runs"].add(run_id)
        RUN_OWNER[run_id] = visitor


def add_job(visitor, job_id):
    if visitor in VISITORS:
        VISITORS[visitor]["jobs"].add(job_id)


def owner(run_id):
    """The visitor a run belongs to; None for a run that is not a live demo visitor's."""
    return RUN_OWNER.get(run_id)


def owns_job(visitor, job_id):
    return visitor in VISITORS and job_id in VISITORS[visitor]["jobs"]


def _registries():
    from backend.evidence import active_evidence
    from backend.folder_runs import RUNS
    from backend.orchestrator import active_runs, run_status_is_terminal
    return active_runs, active_evidence, RUNS, run_status_is_terminal


def _busy(entry):
    active_runs, _evidence, jobs, terminal = _registries()
    return (any(r in active_runs and not terminal(active_runs[r].status) for r in entry["runs"])
            or any(j in jobs and jobs[j]["status"] != "completed" for j in entry["jobs"]))


def _forget(visitor):
    """Remove a visitor from this process; the run ids are returned for the database clean-up."""
    entry = VISITORS.pop(visitor)
    active_runs, active_evidence, jobs, _terminal = _registries()
    for run_id in entry["runs"]:
        active_runs.pop(run_id, None)
        active_evidence.pop(run_id, None)
        RUN_OWNER.pop(run_id, None)
    for job_id in entry["jobs"]:
        jobs.pop(job_id, None)
    return list(entry["runs"])


def sweep(now=None):
    """Forget every visitor idle for IDLE seconds whose tests have finished; returns their run ids."""
    now = time.time() if now is None else now
    gone = []
    for visitor, entry in list(VISITORS.items()):
        if now - entry["last"] >= IDLE and not _busy(entry):
            gone += _forget(visitor)
    return gone


def leave(visitor):
    """Sign-out: stop what is running; the visitor is forgotten as soon as it has stopped."""
    entry = VISITORS.get(visitor)
    if entry is None:
        return []
    active_runs, _evidence, jobs, _terminal = _registries()
    for run_id in entry["runs"]:
        if run_id in active_runs:
            active_runs[run_id].abort_requested = True
    for job_id in entry["jobs"]:
        if job_id in jobs:
            jobs[job_id]["stop_requested"] = True
    entry["last"] = 0
    return sweep()


def scrub(run_ids):
    """Delete the stored steps of these runs; the bare rows stay for the caps."""
    if not run_ids:
        return
    from backend.db import get_db
    from backend.db.models import Run, RunStep
    db = next(get_db())
    try:
        db.query(RunStep).filter(RunStep.run_id.in_(run_ids)).delete(synchronize_session=False)
        db.query(Run).filter(Run.id.in_(run_ids)).update({"result_summary": None}, synchronize_session=False)
        db.commit()
    finally:
        db.close()


def purge_stored(db, org_id):
    """At every start no visitor exists, so nothing of a visitor may remain; rows past the caps' day go."""
    from backend.db.models import Run, RunStep
    ids = [r[0] for r in db.query(Run.id).filter_by(org_id=org_id).all()]
    if ids:
        db.query(RunStep).filter(RunStep.run_id.in_(ids)).delete(synchronize_session=False)
        db.query(Run).filter(Run.id.in_(ids)).update({"result_summary": None}, synchronize_session=False)
    limit = datetime.now(timezone.utc) - timedelta(days=1)
    db.query(Run).filter(Run.org_id == org_id, Run.created_at < limit).delete(synchronize_session=False)
    db.commit()


async def _periodic():
    from starlette.concurrency import run_in_threadpool
    pending = []
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        pending += sweep()
        try:
            await run_in_threadpool(scrub, pending)
            pending = []
        except Exception as exc:  # noqa: BLE001 - kept and tried again at the next sweep
            logger.warning("REQ-612: clearing finished demo visitors failed: %r", exc)


def ensure_sweeper():
    loop = asyncio.get_running_loop()
    if loop not in _sweeping:
        _sweeping.add(loop)
        loop.create_task(_periodic())
