"""REQ-481: backend/evidence_persist.py saves a durable run's evidence in order and can never change a run.

The worker runs as it is, with its own thread, against a stand-in store that records what it is given in order and
fails on request. Records are real EvidenceRecords built through the app's own code.
"""
import base64
import gc
import hashlib
import threading
import time
import weakref

import pytest

from backend import evidence_persist as persist
from backend.evidence import EvidenceRecord

RUN = "3f0c2d1e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
PNG = [b"\x89PNG one", b"\x89PNG two", b"\x89PNG three"]
SHA = [hashlib.sha256(p).hexdigest() for p in PNG]


def url(data):
    return "data:image/png;base64," + base64.b64encode(data).decode()


class Refused(Exception):
    def __init__(self, code):
        super().__init__(f"An error occurred ({code}): a message that may carry anything, sentinel-text")
        self.response = {"Error": {"Code": code}}


class Store:
    def __init__(self):
        self.calls, self.fail, self.gate, self.seals = [], {}, None, []

    def _maybe_fail(self, what):
        if self.gate is not None:
            self.gate.wait(5)
        exc = self.fail.pop(what, None)
        if exc is not None:
            raise exc

    def put_image(self, run_id, name, data):
        self._maybe_fail("image")
        assert hashlib.sha256(data).hexdigest() == name
        self.calls.append(("image", run_id, name))

    def write_record(self, run_id, stored):
        self._maybe_fail("record")
        self.calls.append(("record", run_id, stored["sequence"], stored["final"], len(stored["steps"])))
        return "written"

    def seal(self, run_id):
        self._maybe_fail("seal")
        self.seals.append(run_id)


def a_record(run_id=RUN):
    return EvidenceRecord(run_id, "A run", "api", initiated_by="a@b.example", mode="headless")


def add_step(record, number, picture=None):
    evidence = {"before_screenshot": url(picture)} if picture is not None else {}
    return record.add_step_evidence({"step_number": number, "intent": f"step {number}"}, {"status": "passed", "evidence": evidence})


@pytest.fixture
def store():
    return Store()


@pytest.fixture
def worker(store):
    return persist.Persister(store)


def settle(worker):
    assert worker.drain(5) == 0


@pytest.fixture
def logged():
    """What the app's logger wrote, read with a handler of its own (that logger does not pass its lines on once the
    app has been imported, so pytest's own capture then sees nothing)."""
    import logging
    lines = []

    class Keep(logging.Handler):
        def emit(self, entry):
            lines.append(entry.getMessage())
    log, handler = logging.getLogger("testrobin"), Keep()
    log.addHandler(handler)
    yield lines
    log.removeHandler(handler)


def test_a_durable_run_is_saved_in_order_record_zero_each_step_then_the_final_record(worker, store):
    record = a_record()
    assert worker.begin(RUN, record, durable=True) is True
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    add_step(record, 2, PNG[1])
    worker.step(RUN)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert store.calls == [("record", RUN, 0, False, 0), ("image", RUN, SHA[0]), ("record", RUN, 1, False, 1),
                           ("image", RUN, SHA[1]), ("record", RUN, 2, False, 2), ("record", RUN, 3, True, 2)]
    assert worker.state(RUN) == "stored" and worker.cause(RUN) is None


def test_a_run_reads_saving_until_its_final_record_is_stored(worker, store):
    store.gate = threading.Event()   # the store does not answer yet
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    worker.final(RUN)
    assert worker.state(RUN) == "saving"
    store.gate.set()
    settle(worker)
    assert worker.state(RUN) == "stored"


def test_without_the_final_record_a_run_never_reads_stored(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1)
    worker.step(RUN)
    settle(worker)
    assert worker.state(RUN) == "saving"


@pytest.mark.parametrize("durable, has_store", [(False, True), (True, False), (False, False)])
def test_a_run_that_is_not_durable_never_reaches_the_store_whatever_is_called_later(store, durable, has_store):   # rule 2
    worker = persist.Persister(store if has_store else None)
    record = a_record()
    assert worker.begin(RUN, record, durable=durable) is False
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert store.calls == [] and worker.state(RUN) is None and worker.thread is None


def test_what_is_saved_is_the_record_as_it_was_at_the_call(worker, store):   # rule 3
    store.gate = threading.Event()
    saved = []
    store.write_record = lambda run_id, stored: saved.append(stored) or "written"
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1)
    record.steps[0].tool_args = {"list": [1]}
    worker.step(RUN)
    record.steps[0].tool_args["list"].append(2)      # changed after the call, before the store took it
    record.title = "changed later"
    store.gate.set()
    settle(worker)
    assert saved[1]["steps"][0]["tool_args"] == {"list": [1]} and saved[1]["record"]["title"] == "A run"


def test_nothing_is_handed_over_after_the_final_record(worker, store):   # rule 4
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    worker.final(RUN)
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    worker.final(RUN)
    settle(worker)
    assert store.calls == [("record", RUN, 0, False, 0), ("record", RUN, 1, True, 0)]
    assert worker.state(RUN) == "stored" and worker.cause(RUN) is None   # the later calls did nothing at all


def test_a_picture_is_stored_once_per_run_and_before_the_record_that_names_it(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    add_step(record, 2, PNG[0])          # the same picture again
    worker.step(RUN)
    settle(worker)
    assert [c for c in store.calls if c[0] == "image"] == [("image", RUN, SHA[0])]
    assert store.calls.index(("image", RUN, SHA[0])) < store.calls.index(("record", RUN, 1, False, 1))


@pytest.mark.parametrize("what", ["image", "record"])
def test_a_save_that_fails_marks_the_evidence_incomplete_and_nothing_else(worker, store, what, logged):   # rule 1, clause 7
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    store.fail[what] = Refused("SlowDown")
    add_step(record, 1, PNG[0])
    worker.step(RUN)                      # returns at once; the failure happens on the worker's thread
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "Refused (SlowDown)"
    assert record.overall_status != "pending" and len(record.steps) == 1     # the run and its record are untouched
    assert store.calls[-1] == ("record", RUN, 2, True, 1)                    # later saves are still tried
    assert "sentinel-text" not in "\n".join(logged) and any("incomplete" in line for line in logged)


def test_incomplete_stays_incomplete(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    store.fail["record"] = Refused("AccessDenied")
    worker.step(RUN)
    settle(worker)
    store.fail["record"] = Refused("SlowDown")      # a second failure: the first cause is the one that is kept
    worker.step(RUN)
    settle(worker)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "Refused (AccessDenied)"


def test_a_record_the_codec_refuses_is_incomplete_evidence_and_the_call_returns(worker, store):   # rule 3
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1)
    record.steps[0].tool_args = {"pair": (1, 2)}      # a tuple: JSON would turn it into a list
    worker.step(RUN)
    settle(worker)
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "ValueError"
    assert [c[2] for c in store.calls if c[0] == "record"] == [0]


def test_no_call_raises_even_when_everything_is_broken(store):   # rule 1
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("sentinel-text")
    worker = persist.Persister(store)
    assert worker.begin(RUN, Broken(), durable=True) is True      # kept: the decision stands, the evidence is incomplete
    worker.step(RUN)
    worker.final(RUN)
    worker.step("never-begun")
    worker.final(None)
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "RuntimeError"
    assert worker.state("never-begun") is None


def test_two_runs_keep_their_own_order_and_state(worker, store):
    other = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
    a, b = a_record(RUN), a_record(other)
    worker.begin(RUN, a, durable=True)
    worker.begin(other, b, durable=True)
    store.fail["record"] = Refused("SlowDown")
    add_step(a, 1)
    worker.step(RUN)
    settle(worker)
    b.finalize()
    worker.final(other)
    settle(worker)
    assert worker.state(RUN) == "incomplete" and worker.state(other) == "stored"
    assert [c[2] for c in store.calls if c[0] == "record" and c[1] == other] == [0, 1]


def test_beginning_a_run_twice_keeps_one(worker, store):
    record = a_record()
    assert worker.begin(RUN, record, durable=True) and worker.begin(RUN, record, durable=True)
    settle(worker)
    assert store.calls == [("record", RUN, 0, False, 0)]


def test_at_shutdown_what_could_not_be_saved_in_time_is_marked_incomplete(worker, store):   # rule 5
    store.gate = threading.Event()        # the store never answers within the limit
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    worker.final(RUN)
    ticks = iter(range(0, 1000))
    assert worker.drain(20, clock=lambda: next(ticks), sleep=lambda s: None) == 1
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "not saved before the process stopped"
    store.gate.set()
    settle(worker)
    assert worker.state(RUN) == "incomplete"      # a save that lands after the mark does not turn it back


def test_drain_returns_at_once_when_nothing_is_open(worker):
    ticks = iter(range(0, 1000))
    assert worker.drain(20, clock=lambda: next(ticks), sleep=lambda s: pytest.fail("no wait is needed")) == 0


# --- more cases ------------------------------------------------------------------------

def test_a_run_decided_not_durable_stays_so_when_begin_is_called_again(worker, store):   # rule 2
    record = a_record()
    assert worker.begin(RUN, record, durable=False) is False
    assert worker.begin(RUN, record, durable=True) is False       # the first decision stands
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert store.calls == [] and worker.state(RUN) is None


def test_a_run_decided_durable_stays_so_when_begin_is_called_again_with_no(worker, store):
    record = a_record()
    assert worker.begin(RUN, record, durable=True) is True and worker.begin(RUN, record, durable=False) is True
    settle(worker)
    assert store.calls == [("record", RUN, 0, False, 0)]


def test_record_zero_goes_first_even_when_final_is_called_while_begin_is_still_at_work(worker, store, monkeypatch):   # rule 4
    real, entered, go_on = persist.evidence_codec.to_stored, threading.Event(), threading.Event()

    def slow(record, sequence, final):
        if sequence == 0:
            entered.set()
            go_on.wait(5)
        return real(record, sequence, final)
    monkeypatch.setattr(persist.evidence_codec, "to_stored", slow)
    record = a_record()
    record.finalize()
    beginning = threading.Thread(target=worker.begin, args=(RUN, record, True))
    beginning.start()
    assert entered.wait(5)                                         # begin is inside its snapshot of record 0
    finishing = threading.Thread(target=worker.final, args=(RUN,))
    finishing.start()
    time.sleep(0.1)
    assert store.calls == [] and finishing.is_alive()              # final waits for the run's turn
    go_on.set()
    beginning.join(5), finishing.join(5)
    settle(worker)
    assert store.calls == [("record", RUN, 0, False, 0), ("record", RUN, 1, True, 0)] and worker.state(RUN) == "stored"


def test_a_final_record_the_store_calls_superseded_is_not_stored(worker, store):   # rule 5
    store.write_record = lambda run_id, stored: store.calls.append(("record", run_id, stored["sequence"])) or "superseded"
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "the store holds another writer's record"


def test_with_the_real_store_an_older_stored_record_makes_the_evidence_incomplete(tmp_path):   
    from backend import evidence_store
    from backend.tests.test_req481_evidence_store import S3
    s3 = S3()
    real = evidence_store.EvidenceStore("evidence", s3)
    import json
    s3.objects[f"runs/{RUN}/record.json"] = (json.dumps({"sequence": 5, "final": False}).encode(), '"other"')
    worker = persist.Persister(real)
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert worker.state(RUN) == "incomplete"
    assert json.loads(s3.objects[f"runs/{RUN}/record.json"][0]) == {"sequence": 5, "final": False}


def test_a_final_snapshot_that_fails_never_lets_an_older_save_claim_stored(worker, store):   # rule 5
    store.gate = threading.Event()                 # record 0 is queued but the store has not taken it yet
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    record.title = {"a tuple": (1, 2)}             # the final snapshot will be refused
    worker.final(RUN)
    assert worker.state(RUN) == "incomplete"       # already, before record 0 lands
    store.gate.set()
    settle(worker)
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "ValueError"
    worker.step(RUN)                               # and nothing more is handed over after final
    settle(worker)
    assert [c[2] for c in store.calls if c[0] == "record"] == [0]


def test_progress_records_alone_never_read_stored_even_after_final_was_refused(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1)
    worker.step(RUN)
    settle(worker)
    assert worker.state(RUN) == "saving"
    record.steps[0].tool_args = {"pair": (1, 2)}
    worker.final(RUN)
    settle(worker)
    assert worker.state(RUN) == "incomplete"


@pytest.mark.parametrize("call", ["step", "final"])
def test_a_save_still_taking_its_snapshot_counts_as_open_at_shutdown(worker, store, monkeypatch, call):   # rule 6
    real, entered, go_on = persist.evidence_codec.to_stored, threading.Event(), threading.Event()

    def slow(record, sequence, final):
        if sequence == 1:
            entered.set()
            go_on.wait(5)
        return real(record, sequence, final)
    monkeypatch.setattr(persist.evidence_codec, "to_stored", slow)
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    record.finalize()
    calling = threading.Thread(target=getattr(worker, call), args=(RUN,))
    calling.start()
    assert entered.wait(5)                         # the call was admitted and is inside its snapshot
    started = time.monotonic()
    assert worker.drain(0.05) == 1                 # not saved: it counts, and the limit holds
    assert time.monotonic() - started < 0.5
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "not saved before the process stopped"
    go_on.set()
    calling.join(5)
    settle(worker)
    assert worker.state(RUN) == "incomplete"       # the save that landed afterwards does not turn the mark back
    assert [c[2] for c in store.calls if c[0] == "record"] == [0, 1]


def test_a_call_waiting_for_the_runs_turn_counts_as_open_too(worker, store, monkeypatch):   # admitted, not yet snapshotting
    real, entered, go_on = persist.evidence_codec.to_stored, threading.Event(), threading.Event()

    def slow(record, sequence, final):
        if sequence == 1:
            entered.set()
            go_on.wait(5)
        return real(record, sequence, final)
    monkeypatch.setattr(persist.evidence_codec, "to_stored", slow)
    other = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
    record = a_record()
    worker.begin(RUN, record, durable=True)
    worker.begin(other, a_record(other), durable=True)
    settle(worker)
    first = threading.Thread(target=worker.step, args=(RUN,))
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=worker.step, args=(RUN,))     # waits for the turn the first one holds
    second.start()
    time.sleep(0.1)
    with worker.lock:
        assert worker.runs[RUN]["open"] == 2 and worker.runs[other]["open"] == 0
    assert worker.drain(0.05) == 1 and worker.state(other) == "saving"   # one run, and only that one
    go_on.set()
    first.join(5), second.join(5)
    settle(worker)
    with worker.lock:
        assert worker.runs[RUN]["open"] == 0


def test_calls_that_queue_nothing_close_their_own_count(worker, store):   # rule 6: refused, after final, not durable
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1)
    record.steps[0].tool_args = {"pair": (1, 2)}
    worker.step(RUN)                               # refused by the codec
    record.steps[0].tool_args = None
    record.finalize()
    worker.final(RUN)
    worker.step(RUN)                               # after final: nothing is handed over
    worker.final(RUN)
    settle(worker)
    with worker.lock:
        assert worker.runs[RUN]["open"] == 0
    assert worker.drain(0.05) == 0


def test_drain_gives_back_within_its_limit_even_when_its_own_lock_is_held(worker):   # the lock is inside the budget
    worker.lock.acquire()
    try:
        started = time.monotonic()
        assert worker.drain(0.1) is None
        assert time.monotonic() - started < 0.6
    finally:
        worker.lock.release()


def test_drain_counts_every_run_with_saves_open_also_one_already_incomplete(worker, store):   # rule 6
    store.gate = threading.Event()
    other = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
    worker.begin(RUN, a_record(), durable=True)
    worker.begin(other, a_record(other), durable=True)
    worker._incomplete(RUN, "an earlier failure")
    assert worker.drain(0.05) == 2
    assert worker.cause(RUN) == "an earlier failure" and worker.cause(other) == "not saved before the process stopped"
    store.gate.set()
    settle(worker)


def test_the_record_in_memory_is_let_go_once_final_is_called(worker, store):
    record = a_record()
    add_step(record, 1, PNG[0])
    worker.begin(RUN, record, durable=True)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    seen = weakref.ref(record)
    del record
    gc.collect()
    assert seen() is None and worker.state(RUN) == "stored"


def test_a_worker_thread_that_cannot_be_started_queues_nothing_and_the_counts_stay_right(worker, store, monkeypatch):
    real_start, fail = threading.Thread.start, {"left": 1}

    def start(self):
        if self.name == "evidence-persist" and fail["left"]:
            fail["left"] -= 1
            raise RuntimeError("can't start new thread")
        return real_start(self)
    monkeypatch.setattr(threading.Thread, "start", start)
    record = a_record()
    assert worker.begin(RUN, record, durable=True) is True       # kept; its first save could not be handed over
    with worker.lock:
        assert worker.runs[RUN]["open"] == 0 and worker.jobs.unfinished_tasks == 0 and worker.thread is None
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "RuntimeError"
    assert worker.drain(0.05) == 0
    record.finalize()
    worker.final(RUN)                                            # the thread starts now and the final record is saved
    settle(worker)
    with worker.lock:
        assert worker.runs[RUN]["open"] == 0 and worker.jobs.unfinished_tasks == 0
    assert worker.drain(0.05) == 0 and worker.state(RUN) == "incomplete"
    assert store.calls == [("record", RUN, 1, True, 0)]


# --- rule 7: a picture's bytes are held once per run, however many saves wait ----------------------------------------
def held(worker, run_id=RUN):
    """Every bytes object the worker holds for a run: in its waiting saves and beside them."""
    in_jobs = [value for job in list(worker.jobs.queue) for part in job[1:]
               for value in (part.values() if isinstance(part, dict) else part) if isinstance(value, bytes)]
    return in_jobs + list(worker.runs[run_id]["pending"].values())


def test_waiting_saves_hold_each_picture_once_not_once_per_step(worker, store):
    store.gate = threading.Event()   # the store does not answer: every save after the first waits
    record = a_record()
    worker.begin(RUN, record, durable=True)
    big = [bytes([n]) * 50_000 for n in range(1, 13)]
    for number, picture in enumerate(big, start=1):
        add_step(record, number, picture)
        worker.step(RUN)             # this save's record names every picture so far
    assert sorted(held(worker)) == sorted(big)            # 12 pictures held, not 1 + 2 + ... + 12
    store.gate.set()
    settle(worker)
    assert [c[2] for c in store.calls if c[0] == "image"] == [hashlib.sha256(p).hexdigest() for p in big]
    assert held(worker) == []                              # each is let go once the store has it
    add_step(record, 13, big[0])
    worker.step(RUN)                                       # names twelve stored pictures again
    settle(worker)
    assert held(worker) == []                              # a picture the store has is not held a second time


def test_a_picture_the_store_refused_is_tried_again_by_the_next_save_and_named_only_once_stored(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    store.fail["image"] = Refused("SlowDown")
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    settle(worker)
    assert ("record", RUN, 1, False, 1) not in store.calls and held(worker) == [PNG[0]]   # kept for the next try
    add_step(record, 2, PNG[1])
    worker.step(RUN)
    settle(worker)
    assert store.calls[-3:] == [("image", RUN, SHA[0]), ("image", RUN, SHA[1]), ("record", RUN, 2, False, 2)]
    assert held(worker) == [] and worker.state(RUN) == "incomplete"   # a later success does not undo the failure


@pytest.mark.parametrize("ending", ["stored", "final refused by the store", "final snapshot refused"])
def test_nothing_is_held_for_a_run_once_its_saves_have_ended(worker, store, monkeypatch, ending):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    store.fail["image"] = Refused("SlowDown")   # so a picture is still held when the run ends
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    settle(worker)
    assert held(worker) == [PNG[0]]
    if ending == "stored":
        pass
    elif ending == "final refused by the store":
        store.fail["image"] = Refused("AccessDenied")
    else:
        monkeypatch.setattr(persist.evidence_codec, "to_stored", lambda *a, **k: (_ for _ in ()).throw(ValueError("no")))
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert held(worker) == []
    assert worker.state(RUN) == "incomplete"    # the refused picture of step 1 keeps it so in every ending


def test_a_run_that_is_not_closed_keeps_what_the_store_has_not_taken(worker, store):
    store.fail["image"] = Refused("SlowDown")
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    settle(worker)                               # nothing open, but the run can still hand over: not let go
    assert held(worker) == [PNG[0]]


def test_every_record_written_after_a_failed_save_carries_the_cause_and_none_before_it(worker, store):   # rule 1
    written = []
    plain = store.write_record
    store.write_record = lambda run_id, stored: (written.append(dict(stored)), plain(run_id, stored))[1]
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    store.fail["image"] = Refused("SlowDown")       # the step's picture is refused: that save fails
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    settle(worker)
    record.finalize()
    worker.final(RUN)                               # the final save succeeds, picture and all
    settle(worker)
    assert [(w["sequence"], w.get("incomplete")) for w in written] == [(0, None), (2, "Refused (SlowDown)")]
    assert written[-1]["final"] is True and worker.state(RUN) == "incomplete"
    assert "incomplete" not in written[0]           # a record written while all is well carries no such key


# --- rule 8: the seal ----------------------------------------------------------------------------------------------------
def test_the_seal_follows_the_final_record_of_a_run_none_of_whose_saves_failed(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    settle(worker)
    assert store.seals == [] and worker.state(RUN) == "saving"      # no seal before the final record
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert store.seals == [RUN] and worker.state(RUN) == "stored"


@pytest.mark.parametrize("what", ["image", "record"])
def test_a_run_one_of_whose_saves_failed_is_never_sealed(worker, store, what):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    store.fail[what] = Refused("SlowDown")
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert store.calls[-1][:4] == ("record", RUN, 2, True) and store.seals == [] and worker.state(RUN) == "incomplete"


def test_a_final_record_that_fails_is_not_sealed(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    record.finalize()
    store.fail["record"] = Refused("AccessDenied")
    worker.final(RUN)
    settle(worker)
    assert store.seals == [] and worker.state(RUN) == "incomplete"


def test_a_seal_that_cannot_be_stored_leaves_the_run_incomplete_never_stored(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    store.fail["seal"] = Refused("SlowDown")
    worker.final(RUN)
    settle(worker)
    assert store.seals == [] and worker.state(RUN) == "incomplete" and worker.cause(RUN) == "Refused (SlowDown)"


def test_a_run_marked_incomplete_while_its_final_record_is_in_flight_is_not_sealed(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    plain = store.write_record

    def lands_late(run_id, stored):
        answer = plain(run_id, stored)
        if stored["final"]:
            worker._incomplete(run_id, "not saved before shutdown")   # the shutdown's limit, reached meanwhile (rule 6)
        return answer
    store.write_record = lands_late
    record.finalize()
    worker.final(RUN)
    settle(worker)
    assert store.calls[-1][:4] == ("record", RUN, 1, True) and store.seals == [] and worker.state(RUN) == "incomplete"


# --- rule 9: a run taken from this process is abandoned -------------------------------------------------------------------
def test_an_abandoned_run_stores_nothing_more_and_is_never_sealed(worker, store):
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    before = list(store.calls)
    worker.abandon(RUN)
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    record.finalize()
    worker.final(RUN, "aborted")
    settle(worker)
    assert store.calls == before and store.seals == []
    assert worker.state(RUN) == "incomplete" and worker.cause(RUN) == "the run was taken from this process"
    assert worker.settled(RUN) is True


def test_what_was_queued_before_a_run_was_abandoned_is_not_stored(worker, store):
    import threading
    record = a_record()
    worker.begin(RUN, record, durable=True)
    settle(worker)
    store.gate = threading.Event()                    # the store holds the next call until the gate opens
    add_step(record, 1, PNG[0])
    worker.step(RUN)                                  # in flight, held at its first store call
    add_step(record, 2, PNG[1])
    worker.step(RUN)                                  # queued behind it
    record.finalize()
    worker.final(RUN, "completed")                    # and the final record behind that
    worker.abandon(RUN)
    store.gate.set()
    settle(worker)
    assert not [c for c in store.calls if c[0] == "record" and c[2] >= 1] and store.seals == []
    assert worker.settled(RUN) is True


def test_abandoning_never_raises_and_a_run_that_is_not_kept_is_left_alone(store):
    worker = persist.Persister(store)
    worker.abandon("nobody")
    worker.begin(RUN, a_record(), durable=False)
    worker.abandon(RUN)
    assert worker.state(RUN) is None


def test_the_final_record_carries_the_runs_own_end(worker, store):
    written = []
    plain = store.write_record
    store.write_record = lambda run_id, stored: (written.append(dict(stored)), plain(run_id, stored))[1]
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    record.finalize()
    worker.final(RUN, "aborted")
    settle(worker)
    assert [w.get("ended") for w in written] == [None, None, "aborted"]


def test_the_final_record_carries_the_runs_warnings_as_type_and_text_only(worker, store):   # clause 1a
    written = []
    plain = store.write_record
    store.write_record = lambda run_id, stored: (written.append(dict(stored)), plain(run_id, stored))[1]
    record = a_record()
    worker.begin(RUN, record, durable=True)
    add_step(record, 1, PNG[0])
    worker.step(RUN)
    record.finalize()
    worker.final(RUN, "completed", [{"type": "popup", "text": "A dialog opened.", "other": object()}, "not a warning", None])
    settle(worker)
    assert [w.get("warnings") for w in written] == [None, None, [{"type": "popup", "text": "A dialog opened."}]]
    assert worker.state(RUN) == "stored"


def test_a_final_record_of_a_run_without_warnings_has_no_such_key(worker, store):
    written = []
    plain = store.write_record
    store.write_record = lambda run_id, stored: (written.append(dict(stored)), plain(run_id, stored))[1]
    record = a_record()
    worker.begin(RUN, record, durable=True)
    record.finalize()
    worker.final(RUN, "completed", [])
    settle(worker)
    assert "warnings" not in written[-1] and written[-1]["final"] is True
