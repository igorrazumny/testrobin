"""REQ-481: one worker per process that saves each durable run's evidence as the run goes, in order.

Plan: revision 5, section 2 items 4, 5 and 7 (clause 7 of the requirement).
The run's own code calls begin, step and final and goes on at once; the worker thread stores what they hand over
(backend/evidence_store.py), off the event loop. Nothing here can change a test's result:

1. No call raises. Whatever fails while handing over or storing is caught, logged with a cause that is safe to keep
   (an error's type and a service's code), and marks that run's evidence incomplete. Incomplete stays incomplete.
2. Whether a run is durable is decided once, in begin, and frozen. A run that is not durable (a demo visitor's,
   REQ-612, or a process without a store) is never handed to the store, whatever is called for it later.
3. What is stored is what the record held at the moment of the call: begin, step and final each take a detached
   snapshot (backend/evidence_codec.py) before they return, so later changes to the record in memory cannot reach a
   save already handed over. A record the codec refuses is incomplete evidence, never stored as something else.
4. One run's saves keep their order: record 0, one per step, then the final record, each with the next sequence.
   After the final record nothing more is handed over for that run. A picture is stored before the record that
   names it, and once per run.
5. At shutdown drain() waits up to its limit for the queue to empty; what is left is marked incomplete.

state(run_id) says what a reader may tell the user: None (not durable), "saving", "stored" (the final record and
all its pictures are stored) or "incomplete".
"""
import logging
import queue
import threading
import time

from backend import evidence_codec

logger = logging.getLogger("testrobin")
DRAIN_SECONDS = 20


def cause_of(exc):
    """What the log and the state say of a failure: its type and a service's code, never another library's text."""
    answer = getattr(exc, "response", None)
    code = answer.get("Error", {}).get("Code") if isinstance(answer, dict) else None
    return type(exc).__name__ + (f" ({code})" if isinstance(code, str) and code else "")


class Persister:
    def __init__(self, store):
        self.store = store
        self.jobs = queue.Queue()
        self.runs = {}                     # run_id -> its state; only durable runs are in here
        self.lock = threading.Lock()
        self.thread = None

    # --- what the run's code calls: none of these raises, none waits for the store ---------------------------------
    def begin(self, run_id, record, durable):
        """Start keeping a run's evidence when `durable` and there is a store; True when it is kept."""
        try:
            if not durable or self.store is None:
                return False
            with self.lock:
                if run_id in self.runs:
                    return True
                self.runs[run_id] = {"record": record, "sequence": -1, "final": False, "open": 0, "state": "saving",
                                     "cause": None, "pictures": set()}
            self._hand_over(run_id, final=False)
            return True
        except Exception as exc:  # noqa: BLE001 - rule 1
            self._incomplete(run_id, exc)
            return False

    def step(self, run_id):
        """A step's evidence was added to the record: save the record as it is now."""
        self._safely(run_id, final=False)

    def final(self, run_id):
        """The record is complete (finalized, its narrative settled): save it as the final record."""
        self._safely(run_id, final=True)

    def state(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            return run["state"] if run else None

    def cause(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            return run["cause"] if run else None

    # --- inside ------------------------------------------------------------------------------------------------------
    def _safely(self, run_id, final):
        try:
            self._hand_over(run_id, final)
        except Exception as exc:  # noqa: BLE001 - rule 1
            self._incomplete(run_id, exc)

    def _hand_over(self, run_id, final):
        with self.lock:
            run = self.runs.get(run_id)
            if run is None or run["final"]:      # rule 2: not durable; rule 4: nothing after the final record
                return
            run["sequence"] += 1
            run["final"] = final
            stored, pictures = evidence_codec.to_stored(run["record"], run["sequence"], final)   # rule 3
            run["open"] += 1
            self.jobs.put((run_id, stored, pictures))
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._work, name="evidence-persist", daemon=True)
                self.thread.start()

    def _incomplete(self, run_id, exc):
        said = cause_of(exc)
        with self.lock:
            run = self.runs.get(run_id)
            if run is not None and run["state"] != "incomplete":
                run["state"], run["cause"] = "incomplete", said
        logger.error("REQ-481 evidence of run %s is incomplete: %s", run_id, said)

    def _work(self):
        while True:
            run_id, stored, pictures = self.jobs.get()
            try:
                with self.lock:
                    known = set(self.runs[run_id]["pictures"])
                for name, data in pictures.items():
                    if name not in known:
                        self.store.put_image(run_id, name, data)
                        with self.lock:
                            self.runs[run_id]["pictures"].add(name)
                self.store.write_record(run_id, stored)
                failed = None
            except Exception as exc:  # noqa: BLE001 - rule 1
                failed = exc
            if failed is not None:
                self._incomplete(run_id, failed)
            with self.lock:
                run = self.runs[run_id]
                run["open"] -= 1
                if run["final"] and run["open"] == 0 and run["state"] == "saving":
                    run["state"] = "stored"
            self.jobs.task_done()

    def drain(self, seconds=DRAIN_SECONDS, clock=time.monotonic, sleep=time.sleep):
        """Wait up to `seconds` for every handed-over save; mark what is left incomplete. Returns how many runs
        were left with saves still open."""
        end = clock() + seconds
        while clock() < end:
            with self.lock:
                if not any(run["open"] for run in self.runs.values()):
                    return 0
            sleep(0.05)
        left = 0
        with self.lock:
            for run_id, run in self.runs.items():
                if run["open"] and run["state"] != "incomplete":
                    run["state"], run["cause"] = "incomplete", "not saved before the process stopped"
                    left += 1
                    logger.error("REQ-481 evidence of run %s is incomplete: not saved before the process stopped", run_id)
        return left
