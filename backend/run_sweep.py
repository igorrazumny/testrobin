"""REQ-481 clause 6: a run in progress when the server stops never stays "running".

Plan: revision 5, section 2 item 7. A run's row names its owner (the task
and the process running it, backend/run_owner.py) and carries a heartbeat. This module is the database's side of
that, and nothing calls it yet. Its rules:

1. Ownership and the heartbeat are written by updates that touch only `owner` and `heartbeat_at`; they never
   touch a run's status or its result.
2. A stale heartbeat makes a run a suspect, nothing more. A run is marked interrupted only when its owner is
   gone (run_owner.Owners.verdict): a verdict of alive or unknown leaves the row as it is.
3. The mark is one conditional update from "running", for the owner the verdict was about. So it happens once:
   of two sweepers one wins, and a run its owner has finished in the meantime is not touched.
4. The owner finishes its own run by the same kind of update (finish). When that finds the run no longer
   "running" under its name, the run was taken from it: the owner is told (False), writes nothing, and stops
   the run.
5. A database that cannot be asked decides nothing: every function here lets its error out, and the caller
   tries again later. Nothing is marked from a failed read.

An interrupted run reads as REQ-485's crash-terminal status, "failed", with the message MESSAGE: an execution
error, not a test result.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, update

from backend import run_owner
from backend.db.models import Run

logger = logging.getLogger("testrobin")
MESSAGE = "TestRobin stopped during the run"
INTERRUPTED = "failed"          # backend.orchestrator.RunStatus.FAILED: ended without a normal terminal status
RUNNING = "running"


def _now():
    return datetime.now(timezone.utc)


def claim(row, owner, at=None):
    """Called on a run's row before it is inserted: the run is this owner's from its creation."""
    row.owner, row.heartbeat_at = owner, at or _now()
    return row


def beat(db, owner, at=None):
    """This owner is still running its runs. Returns how many rows said so."""
    done = db.execute(update(Run).where(Run.owner == owner, Run.status == RUNNING)
                      .values(heartbeat_at=at or _now()))
    db.commit()
    return done.rowcount


def suspects(db, owner, at=None):
    """[(run id, its owner)] for every run that reads running under another owner whose heartbeat is older than
    run_owner.STALE_S, or missing. A run with no owner recorded (from before ownership existed) is not listed."""
    limit = (at or _now()) - timedelta(seconds=run_owner.STALE_S)
    rows = db.query(Run.id, Run.owner).filter(
        Run.status == RUNNING, Run.owner.isnot(None), Run.owner != owner,
        or_(Run.heartbeat_at.is_(None), Run.heartbeat_at < limit)).order_by(Run.created_at).all()
    return [(row[0], row[1]) for row in rows]


def interrupt(db, run_id, owner, at=None):
    """Mark one run interrupted, if it still reads running under that owner. True when this call did it."""
    done = db.execute(update(Run).where(Run.id == run_id, Run.status == RUNNING, Run.owner == owner)
                      .values(status=INTERRUPTED, finished_at=at or _now(),
                              result_summary={"status_message": MESSAGE, "interrupted": True}))
    db.commit()
    return done.rowcount == 1


def finish(db, run_id, owner, status, summary, at=None):
    """The owner's own end of its run: written only while the run still reads running under its name. False when
    it does not (rule 4): the caller then writes nothing more of the run."""
    done = db.execute(update(Run).where(Run.id == run_id, Run.status == RUNNING, Run.owner == owner)
                      .values(status=status, finished_at=at or _now(), result_summary=summary))
    db.commit()
    return done.rowcount == 1


def sweep(db, owners, owner, at=None):
    """One pass: every suspect whose owner is gone is marked interrupted. Returns [(run id, what, why)] with what
    one of "interrupted", "taken by another" (the conditional update found it changed), "alive" or "unknown"."""
    seen = []
    for run_id, theirs in suspects(db, owner, at):
        verdict, why = owners.verdict(theirs)
        if verdict != run_owner.GONE:
            seen.append((run_id, verdict, why))
            continue
        if interrupt(db, run_id, theirs, at):
            logger.error("REQ-481 run %s was interrupted: %s", run_id, why)
            seen.append((run_id, "interrupted", why))
        else:
            seen.append((run_id, "taken by another", why))
    return seen
