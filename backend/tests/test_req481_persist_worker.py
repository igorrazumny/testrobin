"""REQ-481: backend/evidence_persist.py saves a durable run's evidence in order and can never change a run.

The worker runs as it is, with its own thread, against a stand-in store that records what it is given in order and
fails on request. Records are real EvidenceRecords built through the app's own code.
"""
import base64
import hashlib
import threading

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
        self.calls, self.fail, self.gate = [], {}, None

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
def test_a_save_that_fails_marks_the_evidence_incomplete_and_nothing_else(worker, store, what, caplog):   # rule 1, clause 7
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
    assert "sentinel-text" not in caplog.text and "incomplete" in caplog.text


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
    assert worker.begin(RUN, Broken(), durable=True) is False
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
