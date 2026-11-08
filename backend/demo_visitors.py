"""REQ-612: every live demo visitor is a separate, temporary sandbox.

The demo has one database user; a visitor is an entry in this process, named by a claim in the
visitor's login. Ownership is decided where a run or suite execution is created (claim), from the
request's context, before anything of it can be read and whatever becomes of the response. Reads
of a visitor's run need that visitor's login; the dashboard fetches pictures with it, so no address
is a credential.

After IDLE seconds without activity (a running test is activity), or at sign-out, the visitor is
revoked and deleted. A run keeps its owner until its task has ended, so no late writer can treat it
as an ordinary run. Nothing here survives a restart, and seed_demo removes what a stopped process
left in the database. Only what the REQ-598 caps count stays: the bare run rows of the last day.
"""
import asyncio
import functools
import logging
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from weakref import WeakSet

logger = logging.getLogger("runrobin")

IDLE = 30 * 60
SWEEP_SECONDS = 60
CURRENT = ContextVar("demo_visitor", default=None)
VISITORS = {}   # visitor id -> {"last", "revoked", "runs": {id: run}, "running": {id: seconds}, "jobs": set}
RUN_OWNER = {}  # run id -> visitor id
_sweeping = WeakSet()


def reset():
    VISITORS.clear(); RUN_OWNER.clear()


def _entry(now):
    return {"last": now, "revoked": False, "runs": {}, "running": set(), "starting": set(), "jobs": set()}


def register(now=None):
    visitor = uuid.uuid4().hex
    VISITORS[visitor] = _entry(time.time() if now is None else now)
    return visitor


def known(visitor):
    """A visitor who may still act; a revoked one may not, even while their last test stops."""
    return visitor in VISITORS and not VISITORS[visitor]["revoked"]


def touch(visitor, now=None):
    if visitor in VISITORS:
        VISITORS[visitor]["last"] = time.time() if now is None else now


def add_run(visitor, run_id, run=None):
    """Own a finished run (claim is the way in for a run that is starting)."""
    if visitor in VISITORS:
        VISITORS[visitor]["runs"][run_id] = run
        RUN_OWNER[run_id] = visitor


def claim(run, now=None):
    """Called where a run is created: if the request came from a visitor, the run is theirs from this moment."""
    visitor = CURRENT.get()
    if visitor is None:
        return
    entry = _live_or_revoked(visitor)
    add_run(visitor, run.run_id, run)
    entry["running"].add(run.run_id)
    entry["starting"].add(run.run_id)
    if entry["revoked"]:
        run.revoked = run.abort_requested = True


def _live_or_revoked(visitor):
    """A visitor who left while their request waited must never make an ordinary, readable run."""
    if visitor not in VISITORS:
        VISITORS[visitor] = {**_entry(0), "revoked": True}
    return VISITORS[visitor]


def claim_job(job_id):
    """True when the job's visitor has already left, so the job must not run."""
    visitor = CURRENT.get()
    if visitor is None:
        return False
    entry = _live_or_revoked(visitor)
    entry["jobs"].add(job_id)
    return entry["revoked"]


def follow(run_id, task):
    """The run's task exists; it holds its visitor until it has ended, however long that takes."""
    visitor = RUN_OWNER.get(run_id)
    if visitor in VISITORS:
        VISITORS[visitor]["starting"].discard(run_id)
    task.add_done_callback(lambda _t: finished(run_id))


def settles(start):
    """Around the start route: a claimed run whose task was never created has nothing left to wait for."""
    @functools.wraps(start)
    async def wrapped(*args, **kwargs):
        try:
            return await start(*args, **kwargs)
        finally:
            entry = VISITORS.get(CURRENT.get())
            for run_id in list(entry["starting"]) if entry else ():
                entry["starting"].discard(run_id)
                finished(run_id)
    return wrapped


def add_job(visitor, job_id):
    if visitor in VISITORS:
        VISITORS[visitor]["jobs"].add(job_id)


def finished(run_id, now=None):
    """The run's task has ended: no writer is left, and the visitor's idle time starts here."""
    visitor = RUN_OWNER.get(run_id)
    if visitor in VISITORS:
        VISITORS[visitor]["running"].discard(run_id)
        touch(visitor, now)


def owner(run_id):
    """The visitor a run belongs to; None for a run that is not a live demo visitor's."""
    return RUN_OWNER.get(run_id)


def may_read(run_id, visitor):
    return visitor is not None and RUN_OWNER.get(run_id) == visitor and known(visitor)


def owns_job(visitor, job_id):
    return known(visitor) and job_id in VISITORS[visitor]["jobs"]


def _registries():
    from backend.evidence import active_evidence
    from backend.folder_runs import RUNS
    from backend.orchestrator import active_runs
    return active_runs, active_evidence, RUNS


def _busy(entry):
    _runs, _evidence, jobs = _registries()
    return (bool(entry["running"])
            or any(j in jobs and jobs[j]["status"] != "completed" for j in entry["jobs"]))


def _forget(visitor):
    """Remove a visitor from this process; the run ids are returned for the database clean-up."""
    entry = VISITORS.pop(visitor)
    active_runs, active_evidence, jobs = _registries()
    for run_id in entry["runs"]:
        active_runs.pop(run_id, None)
        active_evidence.pop(run_id, None)
        RUN_OWNER.pop(run_id, None)
    for job_id in entry["jobs"]:
        jobs.pop(job_id, None)
    return list(entry["runs"])


def sweep(now=None):
    """Forget every revoked or idle visitor whose tests have ended; returns their run ids."""
    now = time.time() if now is None else now
    gone = []
    for visitor, entry in list(VISITORS.items()):
        if _busy(entry):
            if not entry["revoked"]:
                entry["last"] = now  # a running test is activity
            continue
        if entry["revoked"] or now - entry["last"] >= IDLE:
            gone += _forget(visitor)
    return gone


def leave(visitor):
    """Sign-out: access ends now, what is starting or running is stopped, and the rest is deleted once it has."""
    entry = VISITORS.get(visitor)
    if entry is None:
        return []
    entry["revoked"] = True
    for run in entry["runs"].values():
        if run is not None:
            run.revoked = run.abort_requested = True
    _runs, _evidence, jobs = _registries()
    for job_id in entry["jobs"]:
        if job_id in jobs:
            jobs[job_id]["stop_requested"] = True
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


def clean_stored():
    """Nothing of a visitor is written here any more; a task of the previous version, still draining in a
    rolling deploy, may write after this process's startup purge. So the purge repeats for as long as it runs."""
    from backend.db import get_db, use_db
    from backend.db.models import Organization
    if not use_db():
        return
    db = next(get_db())
    try:
        org = db.query(Organization).filter_by(slug="testrobin-demo").first()
        if org is not None:
            purge_stored(db, org.id)
    finally:
        db.close()


async def _periodic():
    from starlette.concurrency import run_in_threadpool
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        sweep()
        try:
            await run_in_threadpool(clean_stored)
        except Exception as exc:  # noqa: BLE001 - tried again at the next sweep
            logger.warning("REQ-612: clearing stored demo data failed: %r", exc)


def ensure_sweeper():
    loop = asyncio.get_running_loop()
    if loop not in _sweeping:
        _sweeping.add(loop)
        loop.create_task(_periodic())
