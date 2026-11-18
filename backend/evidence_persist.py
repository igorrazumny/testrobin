"""REQ-481: one worker per process that saves each durable run's evidence as the run goes, in order.

Plan: revision 5, section 2 items 4, 5 and 7 (clause 7 of the requirement).
The run's own code calls begin, step and final and goes on at once; the worker thread stores what they hand over
(backend/evidence_store.py), off the event loop. Nothing here can change a test's result:

1. No call raises. Whatever fails while handing over or storing is caught, logged with a cause that is safe to keep
   (an error's type and a service's code), and marks that run's evidence incomplete. Incomplete stays incomplete,
   and the first cause is the one kept. It is kept durably too: every record written after a failed save carries
   that cause as "incomplete", the final record included, so the report of a run one of whose saves failed says
   so also when later saves succeeded, and also after a restart (clause 7).
2. Whether a run is durable is decided by the first begin for it, and that decision is kept, yes or no. A run that
   is not durable (a demo visitor's, REQ-612, or a process without a store) is never handed to the store, whatever
   is called for it later, a second begin included.
3. What is stored is what the record held at the moment of the call: begin, step and final each take a detached
   snapshot (backend/evidence_codec.py) before they return. A record the codec refuses is incomplete evidence,
   never stored as something else.
4. One run's saves keep their order: record 0, one per step, then the final record, each with the next sequence.
   One run's calls take their turn one after another, begin's record 0 first, so no call can get between a run's
   start and its first record, or between a sequence and its snapshot. After final is called nothing more is handed
   over for that run, also when the final snapshot itself failed, and the record in memory is let go. A picture is
   stored before the record that names it, and once per run.
5. A run reads "stored" only when the store has accepted its final record: the worker saw "written" for the job
   that carried it. A record the store calls superseded means another writer's record is there: that is incomplete
   evidence, never stored.
6. A save is open from the moment its call is admitted (begin, step or final has found the run), through waiting
   for the run's turn and taking the snapshot, until the worker has finished with it; a call that ends without
   queuing anything closes its own count. At shutdown drain() gives back within its limit, the wait for this
   module's own locks included, and says how many runs still had saves open, whatever their state; those are marked
   incomplete, and a save that lands afterwards does not turn that back.
7. A picture's bytes are held once per run, however many saves wait: from the call that first carried it until the
   store has it, or until the run's saves have ended. A waiting save names its pictures; it does not carry them. So a
   store that is slow or down costs one copy of what it has not taken yet, never one copy per step (measured
   2026-11-18: 50 steps with three 800 kB pictures each would otherwise queue about 3 GB in a 2 GB task, and a
   process that dies of it would change the run, against clause 7).
8. Complete is said once, in the store, and only there. When the store has accepted the final record of a run
   none of whose saves failed, the worker writes the run's seal (runs/<id>/complete.json) and only then reads
   "stored". A failure that shows only during the final save (its answer lost, the shutdown's limit reached while
   it was in flight) leaves no seal, so a report made after a restart reads incomplete exactly as one made before
   it: backend/evidence_read.py decides from the store alone, never from this process's memory. A seal whose own answer is lost leaves this worker reading incomplete while the store may hold
   it; readers go by the store.

9. A run taken from this process (backend/run_sweep.py rule 7) is abandoned here: abandon() closes it, nothing
   more is handed over for it, what is still queued is not stored, and no seal is written. Its evidence is what
   the store held when it was taken.

state(run_id) says what this process knows of its own saves of the run: None (not durable), "saving", "stored"
or "incomplete". Whether a run's evidence is complete is the store's to say (rule 8): a report, and anything else
shown to a user, goes by the seal, not by this.

shared() is the process's one worker, made at first use with the store the environment names (EVIDENCE_BUCKET). With
no bucket named no run is durable (a developer's machine). A bucket that is named but whose store cannot be made is
a failure like any other: runs are kept, and every one of them reads incomplete.
"""
import logging
import queue
import threading
import time

from backend import evidence_codec, evidence_store

logger = logging.getLogger("testrobin")
DRAIN_SECONDS = 20


def cause_of(exc):
    """What the log and the state say of a failure: its type and a service's code, never another library's text."""
    answer = getattr(exc, "response", None)
    code = answer.get("Error", {}).get("Code") if isinstance(answer, dict) else None
    return type(exc).__name__ + (f" ({code})" if isinstance(code, str) and code else "")


class Down:
    """The store of a process whose real one could not be made: it refuses every save, so the evidence of each run
    reads incomplete instead of "not kept", which would say nobody meant to keep it."""

    def put_image(self, run_id, name, data):
        raise evidence_store.Unavailable("the evidence store could not be made when the process started")

    def write_record(self, run_id, stored):
        raise evidence_store.Unavailable("the evidence store could not be made when the process started")

    def publish_report(self, run_id, pdf):
        raise evidence_store.Unavailable("the evidence store could not be made when the process started")

    def seal(self, run_id):
        raise evidence_store.Unavailable("the evidence store could not be made when the process started")

    def read_record(self, run_id):      # a reader gets "unavailable", never "absent" (backend/evidence_read.py)
        return evidence_store.Read("unavailable", cause="the evidence store could not be made when the process started")

    read_report = read_seal = read_record

    def read_image(self, run_id, sha256):
        return self.read_record(run_id)


_shared = None
_shared_lock = threading.Lock()


def shared():
    """This process's worker (see the header). Never raises."""
    global _shared
    with _shared_lock:
        if _shared is None:
            try:
                store = evidence_store.from_environment()
            except Exception as exc:  # noqa: BLE001 - rule 1: the app runs; its evidence reads incomplete
                logger.error("REQ-481 the evidence store could not be made: %s", cause_of(exc))
                store = Down()
            _shared = Persister(store)
        return _shared


class Persister:
    def __init__(self, store):
        self.store = store
        self.jobs = queue.Queue()
        self.runs = {}                     # run_id -> its state, or None for a run decided not durable (rule 2)
        self.lock = threading.Lock()       # guards runs and every state's fields; never held during a snapshot or a store call
        self.thread = None

    # --- what the run's code calls: none of these raises, none waits for the store ---------------------------------
    def begin(self, run_id, record, durable):
        """Decide, once, whether this run's evidence is kept, and hand over record 0. True when it is kept."""
        try:
            with self.lock:
                if run_id in self.runs:                       # rule 2: the first decision stands
                    return self.runs[run_id] is not None
                if not durable or self.store is None:
                    self.runs[run_id] = None
                    return False
                run = {"record": record, "sequence": -1, "closed": False, "open": 1, "state": "saving", "cause": None,
                       "pictures": set(), "pending": {}, "turn": threading.Lock(), "abandoned": False, "ended": None,
                       "warnings": []}
                # open 1: record 0's save is admitted (rule 6); pictures: stored; pending: held, not stored yet (rule 7)
                run["turn"].acquire()                         # rule 4: record 0 goes first, whoever calls next
                self.runs[run_id] = run
            queued = False
            try:
                queued = self._snapshot(run_id, run, final=False)
            except Exception as exc:  # noqa: BLE001 - the run is kept; its first save is not: incomplete
                self._incomplete(run_id, cause_of(exc))
            finally:
                run["turn"].release()
                if not queued:
                    self._not_queued(run)
            return True                                       # the decision, whatever became of record 0
        except Exception as exc:  # noqa: BLE001 - rule 1
            self._incomplete(run_id, cause_of(exc))
            return False

    def step(self, run_id):
        """A step's evidence was added to the record: save the record as it is now."""
        self._hand_over(run_id, final=False)

    def final(self, run_id, ended=None, warnings=None):
        """The record is complete (finalized, its narrative settled): save it as the final record. `ended` is the
        run's own terminal status; the final record carries it, so that a row that missed its end can be given it
        (backend/run_sweep.py rule 6). `warnings` are the run's own (REQ-586), kept with its evidence so that the
        run page shows them again after a restart (REQ-481 clause 1a); only their type and text are kept."""
        try:
            kept = [{"type": str(w.get("type", "")), "text": str(w.get("text", ""))} for w in (warnings or []) if isinstance(w, dict)]
            with self.lock:
                run = self.runs.get(run_id)
                if run is not None:
                    run["ended"], run["warnings"] = ended, kept
        except Exception:  # noqa: BLE001 - rule 1
            pass
        self._hand_over(run_id, final=True)

    def abandon(self, run_id, said="the run was taken from this process"):
        """Rule 9. Never raises."""
        try:
            with self.lock:
                run = self.runs.get(run_id)
                if run is None:
                    return
                run["abandoned"], run["closed"], run["record"] = True, True, None
                if run["state"] != "incomplete":
                    run["state"], run["cause"] = "incomplete", said
                self._let_go(run)
            logger.error("REQ-481 evidence of run %s is abandoned: %s", run_id, said)
        except Exception:  # noqa: BLE001 - rule 1
            pass

    def state(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            return run["state"] if run else None

    def kept(self, run_id):
        """Whether this process decided to keep the run's evidence: True, False (a demo visitor's run, or no store),
        or None for a run this process never began."""
        with self.lock:
            return None if run_id not in self.runs else self.runs[run_id] is not None

    def cause(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            return run["cause"] if run else None

    def settled(self, run_id):
        """Whether nothing more will be saved for the run: its final record was handed over, or could not be, and
        no save of it is open. None for a run that is not durable. Until then a reader waits (a report)."""
        with self.lock:
            run = self.runs.get(run_id)
            return None if run is None else bool(run["closed"] and not run["open"])

    # --- inside ------------------------------------------------------------------------------------------------------
    def _hand_over(self, run_id, final):
        try:
            with self.lock:
                run = self.runs.get(run_id)
                if run is None:                               # rule 2: not durable, or never begun
                    return
                run["open"] += 1                              # rule 6: open from here on, before any waiting
            queued = False
            try:
                with run["turn"]:                             # rule 4: one call of a run at a time
                    queued = self._snapshot(run_id, run, final)
            finally:
                if not queued:
                    self._not_queued(run)
        except Exception as exc:  # noqa: BLE001 - rule 1
            self._incomplete(run_id, cause_of(exc))

    def _not_queued(self, run):
        """A call that was admitted ends without a job for the worker: it closes its own count (rule 6)."""
        with self.lock:
            run["open"] -= 1
            self._let_go(run)

    @staticmethod
    def _let_go(run):
        """With the lock held: once nothing more can be handed over for a run and none of its saves is open, the
        pictures still held for it are let go (rule 7); a picture the store never took is then not retried."""
        if run["closed"] and not run["open"]:
            run["pending"].clear()

    def _snapshot(self, run_id, run, final):
        """With the run's turn held: take the next sequence, snapshot the record and queue the job; True when a job
        was queued. A snapshot that fails marks the evidence incomplete here, before the turn is given up (rule 5:
        no older job can then claim the run is stored)."""
        with self.lock:
            if run["closed"]:
                return False
            run["sequence"] += 1
            sequence, record = run["sequence"], run["record"]
            if final:
                run["closed"] = True                          # nothing after final, whether its snapshot works or not
                run["record"] = None                          # and the record in memory is let go
        try:
            stored, pictures = evidence_codec.to_stored(record, sequence, final)   # rule 3; no lock of the module's dictionary held
            if final and run["ended"]:
                stored = dict(stored, ended=run["ended"])
            if final and run["warnings"]:
                stored = dict(stored, warnings=run["warnings"])
        except Exception as exc:  # noqa: BLE001
            self._incomplete(run_id, cause_of(exc))
            return False
        with self.lock:
            # The worker first, the job second: if the thread cannot be started this raises with nothing queued, and
            # the caller gives its count back. Once the job is in the queue its count belongs to the worker, and
            # nothing after the put can fail.
            if self.thread is None or not self.thread.is_alive():
                thread = threading.Thread(target=self._work, name="evidence-persist", daemon=True)
                thread.start()
                self.thread = thread
            for name, data in pictures.items():               # rule 7: held once, whatever is already waiting
                if name not in run["pictures"]:
                    run["pending"].setdefault(name, data)
            self.jobs.put((run_id, stored, tuple(pictures)))
        return True

    def _incomplete(self, run_id, said):
        with self.lock:
            run = self.runs.get(run_id)
            if run is not None and run["state"] != "incomplete":
                run["state"], run["cause"] = "incomplete", said
        logger.error("REQ-481 evidence of run %s is incomplete: %s", run_id, said)

    def _work(self):
        while True:
            run_id, stored, names = self.jobs.get()
            run = self.runs[run_id]
            failed = None
            try:
                for name in names:
                    with self.lock:
                        if run["abandoned"]:
                            raise RuntimeError("abandoned")   # rule 9: nothing more of this run is stored
                        if name in run["pictures"]:
                            continue
                        data = run["pending"][name]           # held since the call that first carried it (rule 7)
                    self.store.put_image(run_id, name, data)
                    with self.lock:
                        run["pictures"].add(name)
                        run["pending"].pop(name, None)
                with self.lock:                               # rule 1, kept where a restart can read it: a record
                    if run["abandoned"]:
                        raise RuntimeError("abandoned")       # rule 9
                    said = run["cause"] if run["state"] == "incomplete" else None   # written after a failed save says so
                if said is not None:
                    stored = dict(stored, incomplete=said)
                answer = self.store.write_record(run_id, stored)
                if answer != "written":                       # rule 5: superseded, or anything else, is not ours stored
                    failed = "the store holds another writer's record"
                elif stored["final"]:
                    with self.lock:
                        whole = run["state"] == "saving"      # rule 8: no save of this run has failed, up to now
                    if whole:
                        self.store.seal(run_id)
            except Exception as exc:  # noqa: BLE001 - rule 1
                failed = cause_of(exc)
            if failed is not None:
                self._incomplete(run_id, failed)
            with self.lock:
                run["open"] -= 1
                if failed is None and stored["final"] and run["state"] == "saving":
                    run["state"] = "stored"                   # rule 5: the store accepted this run's final record
                self._let_go(run)
            self.jobs.task_done()

    def drain(self, seconds=DRAIN_SECONDS, clock=time.monotonic, sleep=time.sleep):
        """Wait up to `seconds` for every handed-over save, the wait for this module's lock included. Returns how
        many runs still had saves open at the end (0: all saved), each marked incomplete unless it already was; None
        when not even that could be read within the limit."""
        end = clock() + seconds
        while True:
            left = end - clock()
            if not self.lock.acquire(timeout=max(0.0, min(left, 0.05))):
                if left <= 0:
                    logger.error("REQ-481 the evidence worker could not be read within %s s at shutdown", seconds)
                    return None
                continue
            try:
                waiting = [(run_id, run) for run_id, run in self.runs.items() if run is not None and run["open"]]
                if not waiting:
                    return 0
                if left <= 0:
                    for run_id, run in waiting:
                        if run["state"] != "incomplete":
                            run["state"], run["cause"] = "incomplete", "not saved before the process stopped"
                        logger.error("REQ-481 evidence of run %s was not saved before the process stopped", run_id)
                    return len(waiting)
            finally:
                self.lock.release()
            sleep(0.05)
