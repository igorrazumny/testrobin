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

Keeper is the process's side: one thread that beats every BEAT_S seconds and sweeps every SWEEP_S, the first time
at once. It also tells the app when a run it is watching no longer reads running under this process's name
(rule 4), so the app can stop that run. Whatever fails in a round is logged by its type and the next round runs
all the same. shared() makes the process's keeper from its surroundings: in ECS the task's own ARN and an ECS
client; outside ECS the owner reads "local"; in ECS with a task that cannot be read, a name nobody else has, so
that nothing is ever judged by a guess.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, update

from backend import run_owner
from backend.db.models import Run

logger = logging.getLogger("testrobin")
MESSAGE = "TestRobin stopped during the run"
INTERRUPTED = "failed"          # backend.orchestrator.RunStatus.FAILED: ended without a normal terminal status
RUNNING = "running"
BEAT_S = 30
SWEEP_S = 60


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


def still_running(db, owner):
    """The ids of the runs that read running under this owner."""
    return {row[0] for row in db.query(Run.id).filter(Run.owner == owner, Run.status == RUNNING).all()}


class Keeper:
    """`sessions()` gives a database session to use and close; `owners` answers verdicts (run_owner.Owners);
    `taken(run_id)` is called once for a watched run that is no longer this owner's running run."""

    def __init__(self, owner, owners, sessions, taken=None, clock=time.monotonic):
        self.owner, self.owners, self.sessions, self.taken, self.clock = owner, owners, sessions, taken, clock
        self.watched, self.lock, self.swept_at, self.thread = set(), threading.Lock(), None, None

    def watch(self, run_id):
        with self.lock:
            self.watched.add(run_id)

    def unwatch(self, run_id):
        with self.lock:
            self.watched.discard(run_id)

    def once(self):
        """One round: the heartbeat, the watched runs, and the sweep when it is due. Never raises."""
        try:
            db = self.sessions()
        except Exception as exc:  # noqa: BLE001 - rule 5: nothing is decided without the database
            logger.error("REQ-481 the keeper could not reach the database (%s)", type(exc).__name__)
            return
        try:
            self._step("heartbeat", lambda: beat(db, self.owner))
            self._step("watched runs", lambda: self._fence(db))
            now = self.clock()
            if self.swept_at is None or now - self.swept_at >= SWEEP_S:
                self.swept_at = now
                self._step("sweep", lambda: sweep(db, self.owners, self.owner))
        finally:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _step(name, do):
        try:
            do()
        except Exception as exc:  # noqa: BLE001 - logged by type; the next round tries again
            logger.error("REQ-481 the keeper's %s failed (%s)", name, type(exc).__name__)

    def _fence(self, db):
        with self.lock:
            watched = set(self.watched)
        if not watched:
            return
        gone = watched - still_running(db, self.owner)
        for run_id in sorted(gone):
            self.unwatch(run_id)
            logger.error("REQ-481 run %s no longer reads running under this process's name; it is stopped here", run_id)
            if self.taken is not None:
                self.taken(run_id)

    def start(self, sleep=time.sleep, rounds=None):
        """Start the thread, once. It runs for as long as the process does (`rounds` bounds it for a test)."""
        with self.lock:
            if self.thread is not None:
                return self.thread

            def loop():
                done = 0
                while rounds is None or done < rounds:
                    self.once()
                    sleep(BEAT_S)
                    done += 1
            self.thread = threading.Thread(target=loop, name="run-keeper", daemon=True)
            self.thread.start()
            return self.thread


_shared = None
_shared_lock = threading.Lock()


def shared(sessions=None, taken=None, read_arn=run_owner.read_task_arn, ecs_client=None):
    """This process's keeper, made at first use (see the header). Never raises."""
    global _shared
    with _shared_lock:
        if _shared is None:
            ecs = None
            try:
                arn = read_arn()
            except Exception as exc:  # noqa: BLE001 - in ECS and unable to tell which task: no guess
                logger.error("REQ-481 this task's own name could not be read (%s); its runs cannot be judged later", type(exc).__name__)
                arn = "unreadable-" + run_owner.START_ID
            if arn is not None and not arn.startswith("unreadable-"):
                try:
                    ecs = ecs_client() if ecs_client else _ecs()
                except Exception as exc:  # noqa: BLE001 - without it every other task's verdict is unknown
                    logger.error("REQ-481 the ECS client could not be made (%s)", type(exc).__name__)
            if sessions is None:
                from backend.db import get_db
                sessions = lambda: next(get_db())   # noqa: E731
            _shared = Keeper(run_owner.owner_of(arn), run_owner.Owners(arn, ecs), sessions, taken)
        return _shared


def _ecs():
    import boto3
    from botocore.config import Config
    return boto3.client("ecs", config=Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2}))
