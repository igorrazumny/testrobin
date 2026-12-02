"""REQ-481 clause 6: a run in progress when the server stops never stays "running".

Plan: revision 5, section 2 item 7. A run's row names its owner (the task
and the process running it, backend/run_owner.py) and carries a heartbeat. This module is the database's side of
that; backend/main.py claims and ends runs through it and backend/serve.py starts its keeper. Its rules:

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
6. A run that finished is never made an interrupted one. Before a suspect whose owner is gone is marked, the
   evidence store is asked: when it holds the run's final record, the run ended, and its row gets that end (the
   status the record carries, the counts of its steps), not the interruption. When the store cannot be asked the
   run is left as it is and looked at again.
7. A run taken from this process is lost to it for good: Keeper.lost names it, and whoever would still write
   anything of that run asks first (lost(run_id)): step rows, the trace, the evidence worker
   (backend/evidence_persist.py rule 9). So a recovered owner writes nothing more (plan item 7).
   **Taken is read from the run's row and from nowhere else** (held): the row is there and no longer reads
   running under one of this process's names. It is never concluded from an update that matched nothing, which
   may only mean that the names it was given were a moment old, nor from a list of watched runs copied a moment
   ago, which a run that has just ended normally may still be on. So: the owner's own end (end) tries again with
   the names as they are now and calls the run taken only when the row says so; the keeper's fence asks the row
   of each watched run and marks it lost only if it is still watched at that very moment (the owner unwatches
   its run before it writes the end). A row that is not there, or cannot be read, decides nothing.
8. Not knowing who this process is, or having no ECS client, is never settled for good by one failed try: the
   keeper tries again every round, and so does every request to start a run. **Clause 6a: in ECS no run is started
   by a process that has not established its own task's name.** refusal() is asked on every path that admits a
   run (backend/main.py start_run, which the suite runs and the agent runs go through, start-batch and parallel;
   backend/routes/folders.py for a suite run as a whole) before any browser work and before any row: it tries the
   name for a short bounded time and otherwise gives the answer to send, a 500 with Retry-After 60 (never 502 to
   504, which REQ-594's edge reads as waking). So a run's row is only ever claimed under the task's real name: no
   stand-in name is claimed under, and there is nothing to hand over later. Until the name is known the keeper
   carries a placeholder that no row bears. Outside ECS the name is "local" at once and nothing is refused.

An interrupted run reads as REQ-485's crash-terminal status, "failed", with the message MESSAGE: an execution
error, not a test result.

Keeper is the process's side: one thread that beats every BEAT_S seconds and sweeps every SWEEP_S, the first time
at once. It also tells the app when a run it is watching no longer reads running under this process's name
(rule 4), so the app can stop that run. Whatever fails in a round is logged by its type and the next round runs
all the same. shared() makes the process's keeper from its surroundings: in ECS the task's own ARN and an ECS
client; outside ECS the owner reads "local"; in ECS with a task that cannot be read yet, a placeholder no row
bears (rule 8), so that nothing is ever judged, or claimed, by a guess.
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


def _names(owner):
    """One owner's name, or a set of names, as a list."""
    return [owner] if isinstance(owner, str) else sorted(owner)


def beat(db, owner, at=None):
    """This owner is still running its runs. Returns how many rows said so."""
    done = db.execute(update(Run).where(Run.owner.in_(_names(owner)), Run.status == RUNNING)
                      .values(heartbeat_at=at or _now()))
    db.commit()
    return done.rowcount


def suspects(db, owner, at=None):
    """[(run id, its owner)] for every run that reads running under another owner whose heartbeat is older than
    run_owner.STALE_S, or missing. A run with no owner recorded (from before ownership existed) is not listed."""
    limit = (at or _now()) - timedelta(seconds=run_owner.STALE_S)
    rows = db.query(Run.id, Run.owner).filter(
        Run.status == RUNNING, Run.owner.isnot(None), Run.owner.notin_(_names(owner)),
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
    """The owner's own end of its run: written only while the run still reads running under its name (any of its
    names, rule 8). False when it does not (rule 4): the caller then writes nothing more of the run."""
    done = db.execute(update(Run).where(Run.id == run_id, Run.status == RUNNING, Run.owner.in_(_names(owner)))
                      .values(status=status, finished_at=at or _now(), result_summary=summary))
    db.commit()
    return done.rowcount == 1


def stored_end(run_id):
    """Rule 6: what the evidence store holds of a run's end. None when it holds no final record (or nothing is
    kept in this process); (status, summary) when it does; raises when it cannot be told."""
    from backend import evidence_codec, evidence_persist
    store = evidence_persist.shared().store
    if store is None:
        return None
    read = store.read_record(run_id)
    if read.state == "unavailable":
        raise RuntimeError(f"the stored record could not be read ({read.cause})")
    if read.state != "stored" or read.data.get("final") is not True:
        return None
    record, _missing = evidence_codec.from_stored(read.data, lambda name: None)
    total, passed, failed, errors, skipped = record._status_counts()
    return (read.data.get("ended") or "completed",
            {"passed": passed, "failed": failed, "skipped": skipped, "errors": errors, "total": total, "reconciled": True})


def held(db, run_id, owner):
    """Rule 7: what the run's row says of this owner's hold on it: "ours" (it reads running under one of the
    owner's names), "taken" (the row is there and does not), or "absent" (no such row: nothing is known)."""
    row = db.query(Run.status, Run.owner).filter(Run.id == run_id).first()
    db.commit()                                        # end the read's transaction: the next read sees what is new
    if row is None:
        return "absent"
    return "ours" if row[0] == RUNNING and row[1] in _names(owner) else "taken"


def end(db, run_id, names, status, summary, tries=3):
    """The owner's own end of its run, safe against its own change of name (rule 8) in between: "written";
    "taken" when the row says the run is no longer this process's running run; "unknown" when neither could be
    established. `names()` gives the process's names as they are now; it is asked again before every try."""
    for _ in range(tries):
        if finish(db, run_id, names(), status, summary):
            return "written"
        hold = held(db, run_id, names())
        if hold == "taken":
            return "taken"
        if hold == "absent":
            return "unknown"
    return "unknown"


def sweep(db, owners, owner, at=None, ended=None):
    """One pass: every suspect whose owner is gone is marked interrupted, unless the store holds its final record:
    then its row gets that end (rule 6; `ended(run_id)` is stored_end's shape). Returns [(run id, what, why)] with
    what one of "interrupted", "finished", "taken by another" (the conditional update found it changed), "alive"
    or "unknown"."""
    seen = []
    for run_id, theirs in suspects(db, owner, at):
        verdict, why = owners.verdict(theirs)
        if verdict != run_owner.GONE:
            seen.append((run_id, verdict, why))
            continue
        if ended is not None:
            try:
                end = ended(run_id)
            except Exception as exc:  # noqa: BLE001 - rule 6: without the store's answer nothing is decided
                seen.append((run_id, run_owner.UNKNOWN, f"its stored evidence could not be asked about ({type(exc).__name__})"))
                continue
            if end is not None:
                done = finish(db, run_id, theirs, end[0], end[1], at)
                if done:
                    logger.error("REQ-481 run %s had finished before its owner ended; its row now says so", run_id)
                seen.append((run_id, "finished" if done else "taken by another", "the store holds its final record"))
                continue
        if interrupt(db, run_id, theirs, at):
            logger.error("REQ-481 run %s was interrupted: %s", run_id, why)
            seen.append((run_id, "interrupted", why))
        else:
            seen.append((run_id, "taken by another", why))
    return seen


def still_running(db, owner):
    """The ids of the runs that read running under this owner."""
    return {row[0] for row in db.query(Run.id).filter(Run.owner.in_(_names(owner)), Run.status == RUNNING).all()}


class Keeper:
    """`sessions()` gives a database session to use and close; `owners` answers verdicts (run_owner.Owners);
    `taken(run_id)` is called once for a watched run that is no longer this owner's running run."""

    def __init__(self, owner, owners, sessions, taken=None, clock=time.monotonic, ended=None, read_arn=None, make_ecs=None):
        self.owner, self.owners, self.sessions, self.taken, self.clock = owner, owners, sessions, taken, clock
        self.watched, self.lock, self.swept_at, self.thread = set(), threading.Lock(), None, None
        self.ended = ended                 # rule 6: stored_end, or None where nothing is kept
        self.lost = set()                  # rule 7: runs taken from this process
        self.read_arn, self.make_ecs = read_arn, make_ecs   # rule 8: what is still to be found out, else None
        self.naming = threading.Lock()     # one try at the name at a time

    @property
    def names(self):
        """The name a run of this process carries: one, since no run is claimed before it is established (rule 8)."""
        return {self.owner}

    def identify(self):
        """Rule 8: whether this process's name is established (outside ECS: always). While it is not, one more try
        at it. Never raises: a failed try is logged by its type and the next asker tries again."""
        if self.read_arn is None:
            return True
        if not self.naming.acquire(blocking=False):    # another asker is at it: nobody queues behind a slow read
            return self.read_arn is None
        try:
            if self.read_arn is None:
                return True
            try:
                arn = self.read_arn()
            except Exception as exc:  # noqa: BLE001 - not known yet; nothing is guessed
                logger.error("REQ-481 this task's own name could not be read (%s)", type(exc).__name__)
                return False
            if arn is None:
                self.make_ecs = None                   # not in ECS after all: no client is needed
            # the name first, and only then "established": whoever reads read_arn as None finds the real owner
            self.owner, self.owners.me, self.read_arn = run_owner.owner_of(arn), arn, None
            logger.info("REQ-481 this task's name is known now; runs can be started")
            return True
        finally:
            self.naming.release()

    def lose(self, run_id):
        """Rule 7: the run is no longer this process's; nothing more of it is written here."""
        with self.lock:
            self.watched.discard(run_id)
            self.lost.add(run_id)

    def _identity(self):
        """Rule 8: one more try at this task's name and at the ECS client, while either is missing."""
        if self.identify() and self.make_ecs is not None and self.owners.ecs is None:
            self.owners.ecs = self.make_ecs()          # raises again: the next round tries again
            self.make_ecs = None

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
            self._step("identity", self._identity)
            self._step("heartbeat", lambda: beat(db, self.names))
            self._step("watched runs", lambda: self._fence(db))
            now = self.clock()
            if self.swept_at is None or now - self.swept_at >= SWEEP_S:
                self.swept_at = now
                self._step("sweep", lambda: sweep(db, self.owners, self.names, ended=self.ended))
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
        for run_id in sorted(watched):
            if held(db, run_id, self.names) != "taken":
                continue
            with self.lock:                            # rule 7: only a run still watched at this very moment
                if run_id not in self.watched:
                    continue                           # its owner has ended it meanwhile, normally
                self.watched.discard(run_id)
                self.lost.add(run_id)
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
            ecs, again, make = None, None, ecs_client or _ecs
            try:
                arn = read_arn()
            except Exception as exc:  # noqa: BLE001 - in ECS and unable to tell which task: no guess, and rule 8
                logger.error("REQ-481 this task's own name could not be read (%s); no run is started until it is", type(exc).__name__)
                arn, again = "unreadable-" + run_owner.START_ID, read_arn   # a placeholder: no row is claimed under it
            if arn is not None and again is None:
                try:
                    ecs = make()
                except Exception as exc:  # noqa: BLE001 - without it every other task's verdict is unknown; rule 8
                    logger.error("REQ-481 the ECS client could not be made (%s); the keeper tries again every round", type(exc).__name__)
            if sessions is None:
                from backend.db import get_db
                sessions = lambda: next(get_db())   # noqa: E731
            _shared = Keeper(run_owner.owner_of(arn), run_owner.Owners(arn, ecs), sessions, taken, ended=stored_end,
                             read_arn=again, make_ecs=make if arn is not None and ecs is None else None)
        return _shared


def established():
    """(task ARN, start id) of this process once its task's name is established, else None: outside ECS ("local"),
    while the name is still to be read, and for the placeholder of an unreadable name. Reads nothing: what is known."""
    keeper = _shared
    if keeper is None or keeper.read_arn is not None:
        return None
    found = run_owner.parts(keeper.owner)
    if found is None or not run_owner.TASK_ARN.fullmatch(found[0]):
        return None
    return found


def _ecs():
    import boto3
    from botocore.config import Config
    return boto3.client("ecs", config=Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2}))


IDENTITY_WAIT_S = 3.0     # the longest a request to start a run waits for the task's name, whatever a read takes
IDENTITY_PAUSE_S = 0.5
UNAVAILABLE = "TestRobin is starting and cannot run tests yet. Try again in a minute."


async def refusal(wait_s=None, pause=None):
    """Clause 6a (rule 8): None when this process may start a run; else the answer to give instead, after trying
    for the task's name for a short bounded time. Called before any browser work and before any row, so a refused
    request leaves nothing behind and trying again makes one run, not two.

    Once the name is established this returns at once, without giving way to any other request, so nothing a
    caller checked before it can have changed. While it is not, the wait is the caller's own and ends at its own
    deadline: a read that is slow is left to finish by itself, and requests do not queue behind one another.
    A request refused at its deadline stays refused whatever the read it left
    behind finds later. A caller asks before it checks anything that can change."""
    import asyncio
    from fastapi.responses import JSONResponse
    keeper = _shared
    if keeper is not None and keeper.read_arn is None:
        return None
    until = time.monotonic() + (IDENTITY_WAIT_S if wait_s is None else wait_s)   # the deadline first: making the
    while True:                                                                  # keeper counts against it too
        left = until - time.monotonic()
        if left <= 0:
            break
        try:
            if keeper is None:      # a cold process: shared() reads the name itself, off the event loop
                keeper = await asyncio.wait_for(asyncio.to_thread(shared), left)
                continue
            if await asyncio.wait_for(asyncio.to_thread(keeper.identify), left):
                return None
        except asyncio.TimeoutError:
            break
        await asyncio.sleep(min(IDENTITY_PAUSE_S if pause is None else pause, max(until - time.monotonic(), 0)))
    return JSONResponse(status_code=500, headers={"Retry-After": "60"}, content={"error": UNAVAILABLE, "retry": True})


def lost(run_id):
    """Rule 7: whether the run was taken from this process. Never raises; a process without a keeper lost nothing."""
    keeper = _shared
    return keeper is not None and run_id in keeper.lost
