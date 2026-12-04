"""REQ-594 step 6 part 4 (b), b2.1c: the function that runs the owner (deploy/aws/lifecycle/owner_function.py),
TC-REQ-594-82. The adapter's contract, sections 5 and 6 (the step 6 adapter design, v .8).

The loop runs the REAL owner, the REAL mover, owner_store and owner_world on the cycle suite's stand-in for AWS and
the app, here with a clock: a started task runs after START seconds, a change of the name reads INSYNC after SYNC
seconds, a task that is being stopped is stopped after STOP seconds. Time passes only where the function waits.

The process's end is injected and STOPS control flow (Ended), as os._exit does: after it nothing of that Rig is used
again, and what a test then shows is shown on a NEW Rig on the same stand-in account: a new function and world, with
nothing in memory.
"""
import importlib.util
import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
LIFE = HERE.parents[1] / "deploy" / "aws" / "lifecycle"


def load(name, folder=HERE):
    spec = importlib.util.spec_from_file_location(f"function_suite_{name}", folder / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cyc, fmod = load("test_req594_owner_world_cycle"), load("owner_function", LIFE)
base, wmod, store, owner, mover = cyc.base, cyc.wmod, cyc.store, cyc.owner, cyc.mover
NOW = cyc.NOW


class Timed(cyc.Cloud):
    START, SYNC, STOP = 60.0, 40.0, 4.0

    def __init__(self):
        super().__init__()
        self.due, self.sent = {}, {}

    def tick(self):
        for arn, (when, status) in list(self.due.items()):
            if self.clock >= when:
                self.status[arn] = status
                del self.due[arn]

    def update_service(self, cluster, service, desiredCount):
        before = list(self.wanted)
        answer = super().update_service(cluster=cluster, service=service, desiredCount=desiredCount)
        for arn in (before if desiredCount == 0 else self.wanted):
            self.due[arn] = (self.clock + (self.STOP if desiredCount == 0 else self.START), "STOPPED" if desiredCount == 0 else "RUNNING")
        return answer

    def change_resource_record_sets(self, HostedZoneId, ChangeBatch):
        answer = super().change_resource_record_sets(HostedZoneId=HostedZoneId, ChangeBatch=ChangeBatch)
        self.sent[answer["ChangeInfo"]["Id"]] = self.clock
        return answer

    def get_change(self, Id):
        return {"ChangeInfo": {"Id": Id, "Status": "INSYNC" if self.clock - self.sent.get(Id, self.clock - self.SYNC) >= self.SYNC else "PENDING"}}


class Ended(BaseException):
    """The process's end, injected. It is no Exception: nothing between the exit and the test may take it for an error
    and go on, as nothing goes on after os._exit."""


class Killed(BaseException):
    """What the function's timeout does to an invocation that is inside a call, as far as a test can say it: the call
    never returns. A Python finally still runs for it, which a real kill need not allow: what such a case shows is
    therefore read INSIDE the call, before this is raised."""


class Rig:
    """One runtime: the function on a timed cloud. invoke() is one invocation with its own budget of seconds."""

    def __init__(self, cloud=None):
        self.cloud = cloud or Timed()
        self.world = wmod.World(self.cloud.clients(), wmod.config(base.ENVIRON), owner, mover, store, remaining=lambda: 0.0, reserve=0.0,
                                open_=self.cloud.open, clock=lambda: self.cloud.clock)
        self.lines, self.naps, self.exits = [], 0, []
        self.function = fmod.Function(self.world, owner, wmod, log=self.lines.append, sleep=self.nap, exit=self.end)

    def end(self, code):
        """The process's end is recorded and stops control flow; it is not made."""
        self.exits.append(code)
        raise Ended(code)

    def nap(self, seconds):
        self.naps += 1
        self.cloud.clock += seconds
        self.cloud.tick()

    def invoke(self, event=None, budget=300.0, request="r1"):
        began = self.cloud.clock
        return self.function.invoke(event or {}, lambda: budget - (self.cloud.clock - began), request)

    def state(self):
        return self.cloud.table.value(store.OWNER)

    def asleep(self):
        """Put the app to sleep with invocations, as the schedule would: the wait is passed between two of them."""
        self.cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=self.cloud.clock)}
        first = self.invoke()
        waited_for_the_name = self.cloud.SYNC / fmod.WAIT_SECONDS      # the park's change is looked at every 2 s until it reads INSYNC
        assert (first["phase"], first["state"]) == ("waiting", "progress") and self.naps == waited_for_the_name      # and the wait of 120 s is not polled at all
        self.cloud.clock = self.state()["deadline"] + 1
        assert self.invoke()["phase"] == "asleep" and self.cloud.counts == [0]
        return self


def copies(rig, since=0, kind=None, **where):
    """The recovery copies in the log from line `since` on, each parsed; `kind` is the member that says whose receipt it
    is (op, claim, stop), `where` selects by the line's own members."""
    found = [line for line in map(json.loads, rig.lines[since:]) if "owner_receipt" in line and all(line.get(k) == v for k, v in where.items())]
    return [line for line in found if kind is None or kind in line["owner_receipt"]]


def left_behind(rig, seconds=5, receipt=None):
    """A changing worker the world went on without, as within() keeps it: (its thread, what lets it return)."""
    release = threading.Event()
    thread = threading.Thread(target=release.wait, args=(seconds,), daemon=True)
    thread.start()
    rig.world.behind.append(wmod.Left(thread, {}, receipt))
    return thread, release


def test_the_reserve_is_the_sum_of_the_named_bounds_and_no_step_is_begun_below_it():
    r, c, h = wmod.READ_SECONDS, wmod.CHANGE_SECONDS, wmod.HTTP_SECONDS
    need = fmod.step_reserve(wmod)
    assert fmod.STORE_SECONDS == fmod.CONNECT_SECONDS + fmod.SOCKET_SECONDS and fmod.RECEIPT_SECONDS == 4 * fmod.STORE_SECONDS + fmod.LOG_SECONDS + fmod.MARGIN_SECONDS
    assert need == fmod.STORE_SECONDS + 6 * r + 2 * fmod.STORE_SECONDS + 2 * r + max(c, r + h) + fmod.RECEIPT_SECONDS
    rig = Rig()
    reads, rig.world.cached = rig.cloud.table.reads, "the credential of the invocation before"
    answer = rig.invoke(budget=need - 0.5)
    assert rig.world.cached is None                  # a new invocation reads the credential anew
    assert answer["steps"] == 0 and "time is used up" in answer["ended"] and rig.cloud.table.reads == reads
    assert rig.invoke(budget=need)["steps"] == 1 and rig.world.reserve == fmod.RECEIPT_SECONDS and json.loads(rig.lines[-1])["owner"]["phase"] == "awake"


def test_a_whole_wake_is_one_invocation_inside_three_minutes(monkeypatch):
    """Traces 5 and 10: a start of 60 s and a name that reads INSYNC after 40 s."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    began, naps = rig.cloud.clock, rig.naps
    answer = rig.invoke()
    assert (answer["phase"], answer["state"], answer["ended"]) == ("awake", "progress", "the owner has nothing to do at once") and "receipts" not in answer
    assert 100 <= rig.cloud.clock - began <= 180 and rig.naps - naps >= 50 and rig.cloud.counts == [0, 1] and len(rig.cloud.changes) == 2
    assert rig.state()["wake"] == {"pending": 1, "served": 1} and rig.cloud.gate["admission"] == "open"
    assert rig.invoke()["steps"] == 1                # at rest: one look, nothing to do


def test_a_transition_longer_than_the_invocation_goes_on_at_a_later_tick_without_a_second_start():
    rig = Rig().asleep()
    rig.cloud.START = 400.0
    rig.cloud.intent["wake_pending"] = 1
    first = rig.invoke()
    assert first["phase"] == "starting" and "time is used up" in first["ended"] and rig.cloud.counts == [0, 1]
    second = rig.invoke()                            # the next tick, in the same container
    third = rig.invoke() if second["phase"] != "awake" else second
    assert third["phase"] == "awake" and rig.cloud.counts == [0, 1] and rig.state()["wake"]["served"] == 1


def test_a_snapshot_refused_once_is_taken_again_within_seconds_in_a_transition_and_ends_the_invocation_at_rest():
    """Trace 15."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    real, seen = rig.cloud.describe_services, []

    def once(cluster, services):
        if rig.state()["phase"] == "starting" and not seen:
            rig.cloud.spoil = seen.append(rig.cloud.clock) or 1
        return real(cluster=cluster, services=services)
    rig.cloud.describe_services = once
    began = rig.cloud.clock
    assert rig.invoke()["phase"] == "awake" and seen == [began] and rig.cloud.clock - began <= 180      # it cost one wait of 2 s, not a tick
    rig.cloud.describe_services, naps = real, rig.naps
    table, failing = rig.cloud.table.get_item, []     # and a state item that cannot be read: polled by the last phase THIS invocation read
    rig.cloud.intent = {"wake_pending": 1, "seq": 2, "op": base.op("sleep", seq=2, at=rig.cloud.clock)}

    def unread(**asked):
        if rig.state()["phase"] == "parking" and not failing:
            failing.append(1)
            raise base.ClientError({"Error": {"Code": "InternalServerError", "Message": "no"}}, "GetItem")
        return table(**asked)
    rig.cloud.table.get_item = unread
    assert rig.invoke()["phase"] == "waiting" and failing == [1]
    rig.cloud.table.get_item = lambda **asked: (_ for _ in ()).throw(base.ClientError({"Error": {"Code": "InternalServerError", "Message": "no"}}, "GetItem"))
    naps, answer = rig.naps, rig.invoke()
    assert (answer["state"], answer["phase"], answer["steps"]) == ("stopped", None, 1) and rig.naps == naps      # nothing read in THIS invocation: not polled
    rig.cloud.table.get_item = table
    rig.cloud.clock = rig.state()["deadline"] + 1
    assert rig.invoke()["phase"] == "asleep"
    rig.cloud.intent["wake_pending"] = 2
    assert rig.invoke()["phase"] == "awake"
    naps = rig.naps
    rig.cloud.spoil = 1
    answer = rig.invoke()
    assert (answer["state"], answer["phase"], answer["steps"]) == ("stopped", "awake", 1) and rig.naps == naps and "counts 2 running" in answer["text"]


def refuse_the_receipt(rig, times):
    """The table takes the journalled start and then refuses `times` writes: the receipt of the accepted start cannot be kept."""
    real = rig.cloud.update_service

    def accepted(cluster, service, desiredCount):
        answer = real(cluster=cluster, service=service, desiredCount=desiredCount)
        rig.cloud.table.mode = ["raise-before"] * times
        return answer
    rig.cloud.update_service = accepted


def test_a_receipt_the_table_refuses_is_logged_at_once_handed_in_again_and_let_go_when_recorded():
    """Trace 10 of the contract's section 13."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    refuse_the_receipt(rig, 2)
    answer = rig.invoke(request="req-7")
    start = copies(rig, kind="op", request="req-7")      # the start's: written once, by the worker that got its answer, and not again when the step handed it back
    assert len(start) == 1 and start[0]["owner_receipt"]["outcome"] == "accepted" and start[0]["id"] == start[0]["owner_receipt"]["op"]
    assert (start[0]["epoch"], start[0]["request"], start[0]["hand_in"]) == ("e1", "req-7", fmod.HAND_IN)
    assert answer["phase"] == "awake" and "receipts" not in answer and rig.function.receipts == [] and rig.cloud.counts == [0, 1]
    assert rig.function.logged == [] and rig.function.owed == []      # nothing of a copy is kept once its receipt is let go


def test_a_receipt_that_is_still_refused_is_answered_whole_and_handed_in_first_by_the_next_invocation():
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    refuse_the_receipt(rig, 10_000)
    since = len(rig.lines)
    answer = rig.invoke()
    held = answer["receipts"]
    assert len(held) == 1 and held[0]["outcome"] == "accepted" and answer["state"] == "receipt-unsaved" and "time is used up" in answer["ended"]
    assert [c["owner_receipt"] for c in copies(rig, since, kind="op")] == held and rig.cloud.counts == [0, 1]       # logged once, sent once
    rig.cloud.table.mode = []
    after = rig.invoke()                             # the same runtime: it still holds the receipt
    assert after["phase"] == "awake" and "receipts" not in after and rig.cloud.counts == [0, 1]
    assert [c["owner_receipt"] for c in copies(rig, since, kind="op")] == held


def test_a_new_runtime_knows_nothing_and_the_operator_hands_the_logged_receipt_in_with_the_event():
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    refuse_the_receipt(rig, 10_000)
    logged = rig.invoke()["receipts"][0]
    rig.cloud.table.mode = []
    fresh = Rig(rig.cloud)                           # another runtime on the same account
    stuck = fresh.invoke()
    assert (stuck["phase"], stuck["state"]) == ("unresolved", "unresolved") and fresh.cloud.counts == [0, 1]      # the barrier: no receipt, nothing is sent
    answer = fresh.invoke({"receipt": logged})
    assert answer["phase"] == "awake" and fresh.cloud.counts == [0, 1] and fresh.function.receipts == []
    assert fresh.invoke({"receipt": logged})["state"] == "idle"       # handing it in once more changes nothing
    reads = fresh.cloud.table.reads
    for bad in ({"op": "x"}, {"claim": "", "outcome": "accepted", "detail": None}, {"op": "x", "kind": "gate", "outcome": "accepted", "detail": 1}, "receipt", None,
                {"claim": "c", "outcome": "done", "detail": None}, dict(logged, extra=1), dict(logged, op=""), dict(logged, outcome="done")):
        with pytest.raises(ValueError, match="neither a task-count receipt"):
            fresh.invoke({"receipt": bad})
    assert fresh.cloud.table.reads == reads and fresh.function.receipts == []


def test_what_is_not_an_owners_state_and_an_item_that_is_not_activated_end_at_once():
    rig = Rig()
    state = rig.state()
    rig.cloud.table.put(store.OWNER, store.OWNER_VERSION, dict(state, phase="dreaming"), 7)
    answer = rig.invoke()
    assert (answer["state"], answer["phase"], answer["steps"]) == ("stopped", None, 1) and rig.naps == 0 and "no known phase" in answer["text"]
    del rig.cloud.table.item[store.OWNER], rig.cloud.table.item[store.OWNER_VERSION]
    rig.cloud.table.put(store.JOURNAL, store.JOURNAL_VERSION, {k: v for k, v in rig.cloud.table.value(store.JOURNAL).items() if k != "active"}, 10)
    answer = rig.invoke()
    assert (answer["state"], answer["steps"]) == ("inactive", 1) and rig.naps == 0 and rig.cloud.counts == [] and rig.cloud.commands == []


def test_steps_asked_at_once_are_capped_and_a_pending_result_outside_a_transition_is_not_polled():
    rig, asked = Rig(), []
    endless = types.SimpleNamespace(PHASES=owner.PHASES, seen_receipt=owner.seen_receipt, step=lambda env, receipt=None: asked.append(1) or {"state": "conflict", "text": "again", "phase": "awake", "again": True})
    rig.function.owner = endless
    answer = rig.invoke()
    assert answer["steps"] == len(asked) == fmod.STEPS_AT_ONCE and "steps were taken at once" in answer["ended"] and rig.naps == 0
    for state, phase, polled in (("pending", "awake", False), ("unresolved", "unresolved", False), ("waiting", "waiting", False), ("pending", "proving", True), ("unresolved", "parking", True)):
        rig.naps, rig.function.owner = 0, types.SimpleNamespace(PHASES=owner.PHASES, seen_receipt=owner.seen_receipt, step=lambda env, receipt=None, s=state, p=phase: {"state": s, "text": "x", "phase": p, "again": False})
        rig.invoke(budget=fmod.step_reserve(wmod) + 3 * fmod.WAIT_SECONDS + 0.5)
        assert (rig.naps > 0) is polled and rig.naps <= 3, (state, phase, rig.naps)


def test_receipts_are_handed_in_one_per_step_and_the_operators_comes_first():
    rig, handed = Rig(), []
    mine = {"op": "op1", "kind": "scale", "outcome": "accepted", "detail": "d"}
    theirs = {"claim": "c" * 32, "outcome": "accepted", "detail": "/change/C1"}
    rig.function.receipts = [mine]
    rig.function.owner = types.SimpleNamespace(PHASES=owner.PHASES, seen_receipt=owner.seen_receipt, step=lambda env, receipt=None: handed.append(receipt) or {
        "state": "recorded" if receipt else "idle", "text": "x", "phase": "awake", "again": bool(receipt)})
    answer = rig.invoke({"receipt": theirs})
    assert handed == [theirs, mine, None] and answer["steps"] == 3 and "receipts" not in answer and rig.function.receipts == []
    assert answer["handed"] == {"state": "recorded", "text": "x"}      # what the owner answered for the operator's receipt, which is never held (v .7)


SEEN = {"stop": "op9", "kind": "seen", "tasks": ["arn:task/1", "arn:task/2"]}
COUNT = {"op": "op1", "kind": "scale", "outcome": "accepted", "detail": "d"}
NAME = {"claim": "c" * 32, "outcome": "accepted", "detail": "/change/C1"}


def scripted(rig, answer):
    """The function on a stand-in for the owner that answers by `answer(receipt)`; the receipts it was handed, in order."""
    handed = []
    rig.function.owner = types.SimpleNamespace(PHASES=owner.PHASES, seen_receipt=owner.seen_receipt, step=lambda env, receipt=None: handed.append(receipt) or answer(receipt))
    return handed


def test_a_hand_in_is_final_as_recorded_or_as_stale_and_a_stale_receipt_gets_its_own_line_first():
    """Trace 22 (v .7): recorded lets go quietly; stale lets go only with its own line in the log, and is never handed in again."""
    rig = Rig()
    rig.function.receipts = [dict(SEEN), dict(COUNT)]
    handed = scripted(rig, lambda r: {"state": ("stale" if r == SEEN else "recorded") if r else "idle", "text": "why", "phase": "awake", "again": bool(r)})
    answer = rig.invoke()
    assert handed == [SEEN, COUNT, None] and rig.function.receipts == [] and answer["stale"] == [SEEN] and "receipts" not in answer
    stale = [json.loads(line) for line in rig.lines if "owner_receipt_stale" in line]
    assert len(stale) == 1 and stale[0]["owner_receipt_stale"] == SEEN and stale[0]["text"] == "why" and stale[0]["request"] == "r1"
    assert "owner_receipt_stale" not in rig.lines[-1] and json.loads(rig.lines[-1])["owner"] == answer      # its line comes before the answer's
    assert scripted(rig, lambda r: {"state": "idle", "text": "x", "phase": "awake", "again": False}) == [] and rig.invoke()["steps"] == 1 and rig.exits == []


def test_an_observation_a_step_hands_back_is_held_logged_by_its_stop_and_handed_in():
    rig, script = Rig(), [{"state": "receipt-unsaved", "text": "x", "phase": "stopping", "again": False, "receipt": dict(SEEN)},
                          {"state": "recorded", "text": "x", "phase": "stopping", "again": True}, {"state": "idle", "text": "x", "phase": "awake", "again": False}]
    handed = scripted(rig, lambda r: script.pop(0))
    answer = rig.invoke()
    copies = [json.loads(line) for line in rig.lines if '"owner_receipt"' in line]
    assert handed == [None, SEEN, None] and rig.naps == 1 and rig.function.receipts == [] and answer["steps"] == 3
    assert len(copies) == 1 and copies[0]["owner_receipt"] == SEEN and copies[0]["id"] == "op9" and copies[0]["request"] == "r1"


def test_an_events_receipt_comes_first_and_is_never_held_by_the_container():
    """Trace 22: the operator's receipt is handed in during that invocation only. What the owner cannot take is
    answered, and nothing of it stays in the container to come before every later step."""
    rig = Rig()
    rig.function.receipts = [dict(COUNT)]
    handed = scripted(rig, lambda r: {"state": "receipt-unsaved", "text": "not written", "phase": "awake", "again": False, "receipt": r} if r == SEEN
                      else {"state": "recorded" if r else "idle", "text": "x", "phase": "awake", "again": bool(r)})
    answer = rig.invoke({"receipt": dict(SEEN)}, budget=fmod.step_reserve(wmod) + fmod.WAIT_SECONDS + 1)
    assert handed == [SEEN, SEEN] and answer["handed"] == {"state": "receipt-unsaved", "text": "not written"} and rig.function.receipts == [COUNT]
    assert answer["receipts"] == [COUNT] and not any('"owner_receipt"' in line and "op9" in line for line in rig.lines)      # no recovery line: the operator has the file
    handed.clear()
    assert rig.invoke()["steps"] == 2 and handed == [COUNT, None] and rig.function.receipts == []
    with pytest.raises(ValueError, match="nor an observation"):
        rig.invoke({"receipt": dict(SEEN, tasks=[])})      # the owner's own check: an empty list is no observation


# --- the end of an invocation, and the recovery copy (the contract's v .8) ---------------

def chain(error):
    """An exception and everything it was raised during."""
    while error is not None:
        yield error
        error = error.__context__


def after_the_start(rig):
    """Count the store's writes that come AFTER the start's request went out: (sent, stored)."""
    sent, stored, send, store = [], [], rig.cloud.update_service, rig.cloud.update_item

    def sending(**asked):
        sent.append(1)
        return send(**asked)

    def storing(**asked):
        if sent:
            stored.append(1)
        return store(**asked)
    rig.cloud.update_service, rig.cloud.update_item = sending, storing
    return sent, stored


def test_a_log_line_that_cannot_be_written_fails_the_invocation_with_the_whole_receipt_and_claims_nothing():
    """The terminal answer's copy cannot be written, by the worker that got the answer or at the invocation's end. The
    step does not get the answer and makes no store call with it; the invocation fails with the receipt whole; the
    receipt is held and still owed its line, which is the first thing the next invocation writes."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    sent, stored = after_the_start(rig)

    def broken(line):
        raise OSError("the log is gone")
    rig.function.log = broken
    with pytest.raises(RuntimeError) as failed:
        rig.invoke()
    said = str(failed.value)
    receipt = rig.function.receipts[0]
    assert json.dumps(receipt, sort_keys=True) in said and "COULD NOT BE WRITTEN" in said and "NOT CONFIRMED RECORDED" in said and fmod.HAND_IN in said
    assert any(isinstance(error, wmod.Unlogged) and error.receipt == receipt for error in chain(failed.value))      # what ended the step: its own kind of error
    assert receipt["outcome"] == "accepted" and stored == [] and rig.state()["open"]["outcome"] == "dispatching"      # the store was not asked with an answer that has no copy
    assert rig.function.logged == [] and [entry[0] for entry in rig.function.owed] == [receipt] and rig.cloud.counts == [0, 1] and rig.exits == []
    reads = rig.cloud.table.reads
    with pytest.raises(RuntimeError, match="COULD NOT BE WRITTEN"):       # the next invocation: the copy first, and while it fails nothing is handed in
        rig.invoke()
    assert rig.cloud.table.reads == reads and stored == []
    rig.function.log, before = rig.lines.append, len(rig.lines)
    assert rig.invoke()["phase"] == "awake" and json.loads(rig.lines[before])["owner_receipt"] == receipt and len(copies(rig, before, kind="op")) == 1      # written first, then handed in
    assert rig.function.receipts == [] and rig.function.logged == [] and rig.function.owed == []


def test_a_terminal_answer_whose_copy_fails_once_is_not_given_to_the_step_and_is_written_at_the_invocations_end():
    """The answer to the fix design, A. The worker's line fails once. The step ends with Unlogged INSTEAD of the answer,
    before the owner can ask the store with it; the invocation's end writes the line and names the receipt in the
    answer line; and the next invocation hands it in."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    (sent, stored), since, fails = after_the_start(rig), len(rig.lines), [1]

    def log(line):
        if '"owner_receipt"' in line and '"scale"' in line and fails:
            fails.pop()
            raise OSError("the log did not take it")
        rig.lines.append(line)
    rig.function.log = log
    with pytest.raises(wmod.Unlogged) as failed:
        rig.invoke()
    receipt, said = failed.value.receipt, json.loads(rig.lines[-1])["owner"]
    assert receipt["outcome"] == "accepted" and stored == [] and rig.state()["open"]["outcome"] == "dispatching" and rig.exits == []
    assert [line["owner_receipt"] for line in copies(rig, since, kind="op")] == [receipt] and said["receipts"] == [receipt] and said["ended"] == "the invocation failed (Unlogged)"
    assert rig.function.receipts == [receipt] and rig.function.owed == []
    assert rig.invoke()["phase"] == "awake" and rig.function.receipts == [] and len(copies(rig, since, kind="op")) == 1 and rig.cloud.counts == [0, 1]


def test_a_terminal_answer_has_its_copy_before_the_store_is_asked_to_record_it():
    """Trace 23. The start is accepted in time, and the store call that should record
    that never returns. What the log holds is read INSIDE that call: the receipt's copy is there, written by the
    worker that got the answer. A new runtime records it from that copy."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    since, sent, inside, send, store = len(rig.lines), [], [], rig.cloud.update_service, rig.cloud.update_item

    def sending(**asked):
        sent.append(1)
        return send(**asked)

    def never(**asked):
        if sent and not inside:                      # the first store call after the start's answer
            inside.append(copies(rig, since, kind="op"))
            raise Killed()
        return store(**asked)
    rig.cloud.update_service, rig.cloud.update_item = sending, never
    with pytest.raises(Killed):
        rig.invoke()
    op = rig.state()["open"]
    assert len(inside[0]) == 1 and inside[0][0]["owner_receipt"]["outcome"] == "accepted" and inside[0][0]["id"] == op["id"]
    assert op["outcome"] == "dispatching" and rig.cloud.counts == [0, 1] and rig.exits == []
    fresh = Rig(rig.cloud)                           # a new function and world: nothing in memory
    assert fresh.invoke()["state"] == "unresolved" and fresh.cloud.counts == [0, 1]
    answer = fresh.invoke({"receipt": inside[0][0]["owner_receipt"]})
    assert answer["handed"]["state"] == "recorded" and answer["phase"] == "awake" and fresh.cloud.counts == [0, 1] and fresh.exits == []


def slow_start(rig, monkeypatch, late="accepted", last=1.0):
    """A wake whose start does not answer until `release` is set, with every allowance short: the world goes on without
    the change and the step journals it as not answered. `cancelled` makes the stand-in give up WITHOUT dispatching: a
    worker of a process that has ended sends nothing. -> (release, cancelled, the worker threads that were seen)"""
    rig.cloud.intent["wake_pending"] = 1
    release, cancelled, workers, real = threading.Event(), threading.Event(), [], rig.cloud.update_service
    refusal = cyc.ClientError({"Error": {"Code": "ServiceNotActiveException", "Message": "inactive"}}, "UpdateService")

    def slow(**asked):
        workers.append(threading.current_thread())
        release.wait(30)
        if cancelled.is_set():
            raise RuntimeError("the process this worker belonged to has ended; nothing is dispatched")
        time.sleep(0.02)                             # the answer needs a moment: a wait of no length does not find it
        if late == "refused":
            raise refusal
        return real(**asked)
    rig.cloud.update_service = slow
    for module, bounds in ((wmod, {"READ_SECONDS": 0.02, "CHANGE_SECONDS": 0.05, "HTTP_SECONDS": 0.02}),
                           (fmod, {"STORE_SECONDS": 0.01, "RECEIPT_SECONDS": 0.2, "SETTLE_SECONDS": 0.05, "LAST_SECONDS": last, "LOG_SECONDS": 0.05})):
        for name, value in bounds.items():
            monkeypatch.setattr(module, name, value)
    return release, cancelled, workers


@pytest.mark.parametrize("late, ends", [("accepted", "awake"), ("refused", "halted")])
@pytest.mark.parametrize("runtime", ["the same", "a new one"])
def test_a_start_that_answers_in_the_last_wait_is_logged_answered_and_handed_in(monkeypatch, late, ends, runtime):
    """Trace 23 through the REAL owner, mover, store and world. The start's own answer comes after the world went on
    and before the invocation has ended: the step journals the change as not answered; the last wait finds its worker
    returned; the receipt is taken, has its line (the worker's own) and is in the answer, and the invocation returns
    normally. The same runtime's next invocation hands it in first. A NEW runtime knows nothing of it and records the
    logged copy when an operator hands it in. A late acceptance goes on to awake, a late refusal halts."""
    rig = Rig().asleep()
    release, cancelled, workers = slow_start(rig, monkeypatch, late)
    settle, since = rig.world.settle, len(rig.lines)

    def last(seconds):
        if (rig.state().get("open") or {}).get("outcome") == "unknown":      # journalled as not answered: now its answer comes, inside the last wait
            release.set()
        return settle(seconds)
    rig.world.settle = last
    first = rig.invoke(budget=fmod.step_reserve(wmod) + 0.1)      # the change is waited for until only what is kept back is left
    op = rig.state()["open"]
    assert (first["phase"], first["state"], op["outcome"], op["count"]) == ("unresolved", "unresolved", "unknown", 1) and rig.exits == []
    logged = copies(rig, since, kind="op")
    assert len(logged) == 1 and logged[0]["id"] == op["id"] and logged[0]["owner_receipt"]["outcome"] == late and (logged[0]["epoch"], logged[0]["request"]) == ("e1", "r1")
    assert first["receipts"] == [logged[0]["owner_receipt"]] and json.loads(rig.lines[-1])["owner"] == first and rig.world.behind == []
    rig.world.settle = settle
    if runtime == "the same":
        second = rig.invoke()                        # nothing ended: the same function and world, which hold the receipt
        assert second["phase"] == ends and rig.function.receipts == [] and "stale" not in second
    else:
        fresh = Rig(rig.cloud)                       # a new function and world: nothing in memory
        stuck = fresh.invoke()
        assert (stuck["phase"], stuck["state"]) == ("unresolved", "unresolved") and "receipts" not in stuck
        second = fresh.invoke({"receipt": logged[0]["owner_receipt"]})
        assert second["phase"] == ends and second["handed"]["state"] == "recorded" and fresh.function.receipts == [] and fresh.exits == []
    assert rig.cloud.counts == ([0, 1] if late == "accepted" else [0]) and rig.state()["wake"]["served"] == (1 if late == "accepted" else 0)
    assert len(copies(rig, since, kind="op")) == 1 and rig.exits == []
    for worker in workers:
        worker.join(2)


def test_a_process_that_ends_before_the_answer_came_leaves_the_operation_not_answered_for_a_new_runtime(monkeypatch):
    """Trace 23, the other half. The start has not answered when the invocation ends,
    so the process is ended. Nothing of it is a source afterwards: not its heap, and not its worker, which sends
    nothing once its process is gone. A NEW runtime finds the operation not answered, sends nothing and stays there."""
    rig = Rig().asleep()
    release, cancelled, workers = slow_start(rig, monkeypatch, last=0.05)
    since = len(rig.lines)
    try:
        with pytest.raises(Ended):
            rig.invoke(budget=fmod.step_reserve(wmod) + 0.1)
        said = json.loads(rig.lines[-2])["owner"]
        assert (said["phase"], said["state"]) == ("unresolved", "unresolved") and "receipts" not in said and not copies(rig, since, kind="op")
        assert rig.exits == [1] and "the process is ended" in json.loads(rig.lines[-1])["owner"]
        fresh = Rig(rig.cloud)                       # nothing of the ended runtime is used from here on
        for _ in range(2):
            stuck = fresh.invoke()
            assert (stuck["phase"], stuck["state"], stuck["steps"]) == ("unresolved", "unresolved", 1) and "receipts" not in stuck
        assert fresh.cloud.counts == [0] and fresh.state()["open"]["outcome"] == "unknown" and fresh.state()["wake"]["served"] == 0 and fresh.exits == []
    finally:
        cancelled.set()                              # the old worker gives up without dispatching: its process is gone
        release.set()
        for worker in workers:
            worker.join(2)
    assert rig.cloud.counts == [0]


def held_in_the_store(rig, workers, release, since, until):
    """The first store call after the world went on without the start is HELD: inside it the start's answer is let
    come, and what the function then shows is read there, before the call goes on. -> what was read"""
    inside, store = [], rig.cloud.update_item

    def held(**asked):
        if workers and not inside:
            release.set()
            end = time.monotonic() + 2
            while time.monotonic() < end and not until():
                time.sleep(0.005)
            inside.append({"copies": copies(rig, since, kind="op"), "receipts": list(rig.function.receipts),
                           "owed": [entry[0] for entry in rig.function.owed], "logged": list(rig.function.logged)})
            if inside[0]["owed"]:
                raise Killed()                       # this call never returns; what the function showed was read above
        return store(**asked)
    rig.cloud.update_item = held
    return inside


def test_a_late_terminal_answer_gets_its_copy_while_the_handler_is_inside_a_store_call(monkeypatch):
    """Trace 23 (the late half). The handler's thread is inside a store call when the start's own answer comes.
    Its copy is written by the worker that got it, while that call is held, and once only."""
    rig = Rig().asleep()
    release, cancelled, workers = slow_start(rig, monkeypatch)
    since = len(rig.lines)
    inside = held_in_the_store(rig, workers, release, since, lambda: copies(rig, since, kind="op"))
    first = rig.invoke(budget=fmod.step_reserve(wmod) + 0.1)
    assert len(inside[0]["copies"]) == 1 and inside[0]["copies"][0]["owner_receipt"]["outcome"] == "accepted" and inside[0]["owed"] == []
    assert first["receipts"] == [inside[0]["copies"][0]["owner_receipt"]] and len(copies(rig, since, kind="op")) == 1 and rig.exits == []
    assert rig.invoke()["phase"] == "awake" and rig.function.receipts == [] and rig.cloud.counts == [0, 1]
    for worker in workers:
        worker.join(2)


def test_a_late_answer_whose_copy_fails_while_the_handler_is_inside_a_store_call_stays_owed_in_memory(monkeypatch):
    """The limit as it is (the answer to the fix design, A): the handler is inside a store call that does not return
    when the late answer comes and its line fails. The receipt is held and owed while that memory lives; nothing says
    that it was written, and nothing more is promised."""
    rig = Rig().asleep()
    release, cancelled, workers = slow_start(rig, monkeypatch)
    since, good = len(rig.lines), rig.function.log

    def log(line):
        if '"owner_receipt"' in line and '"scale"' in line:
            raise OSError("the log did not take it")
        good(line)
    rig.function.log = log
    inside = held_in_the_store(rig, workers, release, since, lambda: rig.function.receipts)
    with pytest.raises(RuntimeError, match="COULD NOT BE WRITTEN"):      # a Python finally runs after the call that never returns; it says so loudly, and a real kill says nothing
        rig.invoke(budget=fmod.step_reserve(wmod) + 0.1)
    assert len(inside[0]["receipts"]) == 1 and inside[0]["receipts"][0]["outcome"] == "accepted" and inside[0]["owed"] == inside[0]["receipts"]
    assert inside[0]["logged"] == [] and inside[0]["copies"] == [] and not copies(rig, since, kind="op")
    assert rig.function.receipts == inside[0]["receipts"] and [entry[0] for entry in rig.function.owed] == inside[0]["receipts"]      # held once, owed once
    for worker in workers:
        worker.join(2)


def test_a_worker_whose_line_stalls_is_alive_for_the_end_which_does_not_wait_behind_the_writer(monkeypatch):
    """The answer to the fix design, C. A worker that has its answer and is still writing its copy is a live changing
    worker. The handler's own lines wait for the writer no longer than their allowance, the termination line does not
    wait at all, and the process is ended."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    for module, bounds in ((wmod, {"READ_SECONDS": 0.02, "CHANGE_SECONDS": 0.05, "HTTP_SECONDS": 0.02}),
                           (fmod, {"STORE_SECONDS": 0.01, "RECEIPT_SECONDS": 0.2, "SETTLE_SECONDS": 0.05, "LAST_SECONDS": 0.05, "LOG_SECONDS": 0.05})):
        for name, value in bounds.items():
            monkeypatch.setattr(module, name, value)
    stall, writers, good, since = threading.Event(), [], rig.function.log, len(rig.lines)

    def log(line):
        if '"owner_receipt"' in line and '"scale"' in line:
            writers.append(threading.current_thread())
            stall.wait(10)                           # standard output does not take the worker's line
        good(line)
    rig.function.log = log
    try:
        with pytest.raises(Ended):
            rig.invoke(budget=fmod.step_reserve(wmod) + 0.1)
        assert rig.exits == [1] and len(writers) == 1 and writers[0].is_alive() and writers[0] is not threading.current_thread()
        assert not any("the process is ended" in line or '"steps"' in line for line in rig.lines[since:])      # neither line waited for the occupied writer
        assert rig.state()["open"]["outcome"] == "unknown" and rig.cloud.counts == [0, 1]      # the answer was never the step's: journalled as not answered
    finally:
        stall.set()
        for writer in writers:
            writer.join(2)


def test_no_step_is_begun_while_a_change_left_behind_has_not_returned_and_the_process_is_then_ended(monkeypatch):
    rig = Rig()
    monkeypatch.setattr(fmod, "SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(fmod, "LAST_SECONDS", 0.05)
    thread, release = left_behind(rig)               # as the world keeps a call it went on without
    reads = rig.cloud.table.reads
    try:
        with pytest.raises(Ended):
            rig.invoke()
        said = json.loads(rig.lines[-2])["owner"]    # the answer line, then the line of the end, then the end
        assert said["steps"] == 0 and "has not returned" in said["ended"] and rig.cloud.table.reads == reads
        assert rig.exits == [1] and "the process is ended" in json.loads(rig.lines[-1])["owner"]
    finally:
        release.set()
        thread.join(2)


def test_a_change_left_behind_that_returns_before_a_step_lets_the_step_begin_and_the_invocation_return():
    rig = Rig()
    thread, release = left_behind(rig)
    threading.Timer(0.05, release.set).start()
    assert rig.invoke()["steps"] == 1 and rig.exits == [] and rig.world.behind == []
    thread.join(2)


UNKNOWN = dict(COUNT, outcome="unknown", detail="no answer")


@pytest.mark.parametrize("fails", ["the step", "a recovery line", "the answer line", "the termination line"])
def test_no_failure_keeps_a_live_changing_worker_from_being_ended(monkeypatch, fails):
    """Trace 23. A changing worker lives, and the step raises after its dispatch, or a
    line cannot be written: the process is ended all the same, and what could be logged was. A Python exception alone
    ends no runtime."""
    rig, threads = Rig(), []
    monkeypatch.setattr(fmod, "SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(fmod, "LAST_SECONDS", 0.01)

    def step(env, receipt=None):
        threads.append(left_behind(rig))             # the change this step sent, which does not return
        if fails == "the step":
            raise RuntimeError("after the dispatch")
        if fails == "a recovery line":
            return {"state": "receipt-unsaved", "text": "not answered", "phase": "starting", "again": False, "receipt": dict(UNKNOWN)}
        return {"state": "unresolved", "text": "not answered", "phase": "unresolved", "again": False}
    rig.function.owner = types.SimpleNamespace(PHASES=owner.PHASES, seen_receipt=owner.seen_receipt, step=step)
    wrong = {"a recovery line": '"owner_receipt"', "the answer line": '"steps"', "the termination line": "the process is ended"}.get(fails)

    def log(line):
        if wrong and wrong in line:
            raise OSError("the log did not take it")
        rig.lines.append(line)
    rig.function.log = log
    try:
        with pytest.raises(Ended):
            rig.invoke()
        answered = [json.loads(line)["owner"] for line in rig.lines if '"steps"' in line]
        assert rig.exits == [1] and sum("the process is ended" in line for line in rig.lines) == (0 if fails == "the termination line" else 1)
        if fails == "the step":
            assert answered[-1]["ended"] == "the invocation failed (RuntimeError)"
        if fails == "a recovery line":               # its own line could not be written; the answer line still names it whole
            assert answered[-1]["receipts"] == [UNKNOWN] and answered[-1]["ended"] == "the invocation failed (RuntimeError)"
        if fails == "the answer line":
            assert answered == []
    finally:
        for thread, release in threads:
            release.set()
            thread.join(2)


@pytest.mark.parametrize("fails, error", [("the step", RuntimeError), ("a recovery line", RuntimeError), ("the answer line", OSError)])
def test_the_same_failures_with_no_worker_alive_are_the_invocations_error_and_end_no_process(fails, error):
    """An error of an invocation ends nothing by itself: the runtime goes on, the receipts stay held, and a line that
    is still owed is the first thing the next invocation writes."""
    rig = Rig()

    def step(env, receipt=None):
        if fails == "the step":
            raise RuntimeError("a failure of the step")
        if fails == "a recovery line":
            return {"state": "receipt-unsaved", "text": "not answered", "phase": "starting", "again": False, "receipt": dict(UNKNOWN)}
        return {"state": "idle", "text": "x", "phase": "awake", "again": False}
    rig.function.owner = types.SimpleNamespace(PHASES=owner.PHASES, seen_receipt=owner.seen_receipt, step=step)
    wrong = {"a recovery line": '"owner_receipt"', "the answer line": '"steps"'}.get(fails)

    def log(line):
        if wrong and wrong in line:
            raise OSError("the log did not take it")
        rig.lines.append(line)
    rig.function.log = log
    with pytest.raises(error):
        rig.invoke()
    held = [UNKNOWN] if fails == "a recovery line" else []
    assert rig.exits == [] and rig.function.receipts == held and [entry[0] for entry in rig.function.owed] == held
    if fails == "the step":
        assert json.loads(rig.lines[-1])["owner"]["ended"] == "the invocation failed (RuntimeError)"
    rig.function.log, before = rig.lines.append, len(rig.lines)
    handed = scripted(rig, lambda r: {"state": "recorded" if r else "idle", "text": "x", "phase": "awake", "again": bool(r)})
    answer = rig.invoke()                            # the same runtime, which was not ended
    assert handed == held + [None] and rig.function.receipts == [] and "receipts" not in answer and rig.exits == []
    assert [line["owner_receipt"] for line in copies(rig, before)] == held and (not held or "owner_receipt" in json.loads(rig.lines[before]))


def test_a_receipt_that_finishes_during_the_last_wait_is_logged_and_answered_before_a_normal_return():
    """A worker that completes during the last wait."""
    rig = Rig()

    class Worker:
        alive = True

        def is_alive(self):
            return self.alive

        def join(self, seconds):
            if seconds <= fmod.LAST_SECONDS + 0.001:
                self.alive = False
    rig.world.behind.append(wmod.Left(Worker(), {"answer": "done"}, lambda answer, failed: dict(COUNT)))
    answer = rig.invoke()
    assert [line["owner_receipt"] for line in copies(rig)] == [COUNT] and answer["receipts"] == [COUNT] and json.loads(rig.lines[-1])["owner"] == answer
    assert rig.exits == [] and rig.world.behind == [] and rig.world.lates == []


def test_a_steps_admission_is_checked_again_after_the_recovery_lines():
    """A recovery line takes the time a step would need."""
    rig, need, started = Rig(), fmod.step_reserve(wmod), []
    rig.function.hold(dict(COUNT))

    def log(line):
        rig.lines.append(line)
        if '"owner_receipt"' in line:
            rig.cloud.clock += fmod.LOG_SECONDS
    rig.function.log = log
    scripted(rig, lambda r: started.append(rig.world.remaining()) or {"state": "recorded" if r else "idle", "text": "x", "phase": "awake", "again": bool(r)})
    answer = rig.invoke(budget=need + 0.5)
    assert started == [] and answer["steps"] == 0 and "time is used up" in answer["ended"] and answer["receipts"] == [COUNT]      # ended cleanly, the receipt still held
    assert rig.invoke(budget=need + 0.5)["steps"] == 2 and rig.function.receipts == []      # its line is written: the next one has the time


def test_a_batch_of_late_receipts_is_held_whole_before_its_first_line_is_written():
    """Trace 22: what the world gives for changes that answered late is held as a batch; a log line that fails midway
    loses none of them and the invocation fails with that receipt whole. Its end tries the lines again (v .8), and the
    next invocation hands both in."""
    rig, batches, fails, lines = Rig(), [[dict(COUNT), dict(NAME)]], [1], []
    rig.world.late = lambda: batches.pop() if batches else []

    def log(line):
        if '"owner_receipt"' in line and '"op1"' in line and fails:      # the FIRST line of the batch fails: the second receipt must be held all the same
            fails.pop()
            raise OSError("the log did not take it")
        lines.append(line)
    rig.function.log = log
    handed = scripted(rig, lambda r: {"state": "recorded" if r else "idle", "text": "x", "phase": "awake", "again": bool(r)})
    with pytest.raises(RuntimeError, match="A RECEIPT COULD NOT BE WRITTEN TO THE LOG") as failed:
        rig.invoke()
    written = lambda: [json.loads(line) for line in lines if '"owner_receipt"' in line]      # noqa: E731
    assert '"op1"' in str(failed.value) and handed == [] and rig.function.receipts == [COUNT, NAME]
    assert [c["id"] for c in written()] == ["op1", NAME["claim"]] and rig.function.owed == [] and rig.function.logged == [COUNT, NAME]      # written at that invocation's end
    answer = rig.invoke()
    assert [c["id"] for c in written()] == ["op1", NAME["claim"]] and all(c["hand_in"] == fmod.HAND_IN for c in written())      # once each
    assert handed == [COUNT, NAME, None] and rig.function.receipts == [] and "receipts" not in answer
    late, batches = Rig(), [[dict(COUNT)]]               # and what has answered is taken, logged and answered although no step can be begun any more
    late.world.late = lambda: batches.pop() if batches else []
    answer = late.invoke(budget=0.0)
    assert answer["steps"] == 0 and answer["receipts"] == [COUNT] and json.loads(late.lines[-2])["owner_receipt"] == COUNT and json.loads(late.lines[-1])["owner"] == answer


def test_the_lambda_entry_builds_each_client_with_one_attempt_once_per_runtime(monkeypatch, capsys):
    cloud, made = Timed(), []
    boto3 = types.SimpleNamespace(client=lambda name, config: made.append((name, config)) or cloud)
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.syspath_prepend(str(LIFE))
    for name in ("owner", "origin_mover", "owner_store", "owner_world"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    for name, value in base.ENVIRON.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(fmod, "_FUNCTION", None)
    context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: 300_000, aws_request_id="req-1")
    cloud.open = None                                # at rest the app is not asked; the world's own opener is never used here
    first = fmod.handler({}, context)
    assert first["phase"] == "awake" and first["steps"] == 1 and sorted(name for name, _ in made) == ["dynamodb", "ec2", "ecs", "route53", "ssm"]
    assert all(config.retries == {"total_max_attempts": 1} and (config.connect_timeout, config.read_timeout) == (fmod.CONNECT_SECONDS, fmod.SOCKET_SECONDS) for _, config in made)
    second = fmod.handler({"nudge": 1}, context)
    assert len(made) == 5                            # the second invocation of the runtime builds nothing
    assert [json.loads(line)["owner"] for line in capsys.readouterr().out.splitlines()] == [first, second]      # each answer line whole, with its end, on standard output


def test_the_last_wait_is_inside_what_is_left_less_the_allowance_of_a_line():
    rig, waits = Rig(), []
    rig.world.settle = lambda seconds: waits.append(seconds) or 0
    scripted(rig, lambda r: {"state": "idle", "text": "x", "phase": "awake", "again": False})
    for budget in (300.0, fmod.LOG_SECONDS + 0.5, fmod.LOG_SECONDS - 0.4, 0.0):
        rig.invoke(budget=budget)
    assert waits[1::2] == [fmod.LAST_SECONDS, 0.5, 0.0, 0.0] and waits[0] == fmod.SETTLE_SECONDS and waits[2::2] == [0.0, 0.0, 0.0]


def test_a_receipt_that_says_less_than_a_terminal_answer_gets_its_line_when_the_step_hands_it_back():
    """The contract's section 6, point 1: a not-answered receipt is the owner's own, made behind the store. It has its
    line as soon as the step hands it back, before the function waits and before any hand-in, with the owner's epoch
    and the request id."""
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    since, at_the_wait, nap = len(rig.lines), [], rig.nap

    def unanswered(count, op, epoch=None):           # no terminal answer: there is nothing for a worker to copy
        rig.cloud.table.mode = ["raise-before"] * 10_000
        return "unknown", "a connection error"

    def waiting(seconds):
        at_the_wait.append(len(copies(rig, since, kind="op")))
        nap(seconds)
    rig.world.scale, rig.function.sleep = unanswered, waiting
    answer = rig.invoke(request="req-3")
    written = copies(rig, since, kind="op")
    assert len(written) == 1 and written[0]["owner_receipt"]["outcome"] == "unknown" and (written[0]["epoch"], written[0]["request"]) == ("e1", "req-3")
    assert answer["receipts"] == [written[0]["owner_receipt"]] and answer["state"] == "receipt-unsaved" and at_the_wait and set(at_the_wait) == {1}


def test_a_receipt_the_owner_let_go_by_itself_is_put_on_record_by_a_function_that_never_held_it():
    """The adapter's contract v .9, section 6, point 6 (the owner's trace 39): the owner dealt with its own `held` in a
    step with no receipt handed in, and answers stale with that receipt under released. A function that started cold
    and holds nothing writes the stale line and names the receipt in its answer; it is not handed in and not kept."""
    rig = Rig()
    answers = [{"state": "stale", "text": "that claim is not in the journal, and it can no longer be written", "phase": "parking", "again": True, "released": dict(NAME)},
               {"state": "idle", "text": "nothing is wanted", "phase": "awake", "again": False}]
    handed = scripted(rig, lambda r: answers.pop(0))
    answer = rig.invoke()
    assert handed == [None, None] and rig.function.receipts == [] and answer["stale"] == [NAME] and "receipts" not in answer
    stale = [json.loads(line) for line in rig.lines if "owner_receipt_stale" in line]
    assert len(stale) == 1 and stale[0]["owner_receipt_stale"] == NAME and "can no longer be written" in stale[0]["text"] and stale[0]["request"] == "r1"
    assert "owner_receipt_stale" not in rig.lines[-1] and json.loads(rig.lines[-1])["owner"] == answer      # its line comes before the answer's


def test_a_line_is_one_write_with_its_end_and_is_flushed(monkeypatch):
    calls = []
    monkeypatch.setattr(fmod.sys, "stdout", types.SimpleNamespace(write=lambda value: calls.append(("write", value)), flush=lambda: calls.append(("flush",))))
    fmod.out("a line")
    assert calls == [("write", "a line\n"), ("flush",)]


def test_a_worker_that_finishes_between_the_two_looks_of_the_drain_is_taken_before_a_normal_return():
    """The answer to the fix design, C: a look that says "none alive" never ends the drain while a result that came is
    not taken. The worker is alive when the drain takes what has come, and has finished when it looks at what lives."""
    rig, looks = Rig(), []

    class Worker:
        def is_alive(self):
            looks.append(1)
            return len(looks) <= 3                   # alive for the settle before the step, the last wait and the drain's first take; then finished

        def join(self, seconds):
            pass
    rig.world.behind.append(wmod.Left(Worker(), {"answer": "done"}, lambda answer, failed: dict(COUNT)))
    answer = rig.invoke()
    assert answer["receipts"] == [COUNT] and [line["owner_receipt"] for line in copies(rig)] == [COUNT] and rig.exits == [] and rig.world.behind == []


def test_a_line_that_fails_only_at_the_invocations_end_fails_the_invocation_and_the_answer_line_names_the_receipt():
    rig, asked = Rig(), []
    rig.world.late = lambda: [dict(COUNT)] if asked.append(1) or len(asked) == 2 else []      # nothing before the admission; one receipt at the drain

    def log(line):
        if '"owner_receipt"' in line:
            raise OSError("the log did not take it")
        rig.lines.append(line)
    rig.function.log = log
    with pytest.raises(RuntimeError, match="A RECEIPT COULD NOT BE WRITTEN TO THE LOG"):
        rig.invoke(budget=0.0)                       # no step is begun: the stepping ends for its time, and the receipt comes at the end
    said = json.loads(rig.lines[-1])["owner"]
    assert said["receipts"] == [COUNT] and said["ended"] == "the invocation failed (RuntimeError)" and said["steps"] == 0
    assert rig.function.receipts == [COUNT] and [entry[0] for entry in rig.function.owed] == [COUNT] and rig.exits == []


def test_a_copy_that_its_worker_writes_while_the_handler_waits_for_the_writer_is_written_once(monkeypatch):
    rig, gate, entered = Rig(), threading.Event(), threading.Event()
    monkeypatch.setattr(fmod, "LOG_SECONDS", 5.0)

    def log(line):
        entered.set()
        gate.wait(5)                                 # the worker has the writer, and its write takes a moment
        rig.lines.append(line)
    rig.function.log = log
    worker = threading.Thread(target=rig.function.note, args=(dict(COUNT), "e1", "r1"), daemon=True)
    worker.start()
    assert entered.wait(2) and [entry[0] for entry in rig.function.owed] == [COUNT]      # retained, its line owed, before the write has returned
    threading.Timer(0.05, gate.set).start()
    rig.function.copy()                              # the handler wants the same line: it waits for the writer and then finds it written
    worker.join(2)
    assert len(copies(rig)) == 1 and rig.function.logged == [COUNT] and rig.function.owed == [] and rig.function.receipts == []


# --- a receipt the owner let go by itself, whose line cannot be written (the adapter's contract v .10, section 6 point 6,
# --- trace 24) ---
RELEASED = {"claim": "e" * 32, "outcome": "refused", "detail": mover.NEVER_SENT}
IDLE = {"state": "idle", "text": "nothing is wanted", "phase": "awake", "again": False}


def deaf_to(rig, broken):
    """A log that takes no line of which `broken` says so; every other line is written."""
    def log(line):
        if broken(line):
            raise OSError("the log takes no such line")
        rig.lines.append(line)
    rig.function.log = log


def stale_lines(rig, since=0):
    return [json.loads(line) for line in rig.lines[since:] if "owner_receipt_stale" in line]


def test_a_released_receipt_whose_line_fails_keeps_its_record_until_a_later_invocation_writes_it():
    """Through the REAL owner, in a runtime that starts cold with `held` in the state. The owner clears `held`; the
    stale line fails while the answer line is written. The record was kept before the line was tried: the invocation
    fails with it whole in its error, the answer names the receipt, nothing hands it in; and the next invocation writes
    the line once, first thing, with the first invocation's text, epoch and request id."""
    rig = Rig()
    state = rig.state()
    state["held"] = dict(RELEASED)
    rig.cloud.table.put(store.OWNER, store.OWNER_VERSION, state, int(rig.cloud.table.item[store.OWNER_VERSION]["N"]))
    deaf_to(rig, lambda line: "owner_receipt_stale" in line)
    with pytest.raises(fmod.LineLost) as lost:
        rig.invoke(request="r1")
    (record,) = rig.function.disposed
    assert rig.state()["held"] is None and rig.function.receipts == [] and (record[0], record[2], record[3]) == (RELEASED, "e1", "r1") and rig.exits == []
    assert isinstance(lost.value, OSError) and fmod.stale_line(*record) in str(lost.value) and "not to be handed in" in str(lost.value)
    answer = json.loads(rig.lines[-1])["owner"]
    assert answer["stale"] == [RELEASED] and "receipts" not in answer and answer["ended"] == "the invocation failed (LineLost)" and stale_lines(rig) == []
    rig.function.log, since = rig.lines.append, len(rig.lines)
    again = rig.invoke(request="r2")
    assert rig.lines[since] == fmod.stale_line(*record) and len(stale_lines(rig)) == 1 and (stale_lines(rig)[0]["request"], stale_lines(rig)[0]["epoch"]) == ("r1", "e1")
    assert rig.function.disposed == [] and rig.function.receipts == [] and "stale" not in again and rig.state()["held"] is None


def test_a_record_that_is_owed_its_line_comes_before_any_further_step_and_is_named_while_it_is_owed():
    """With every line failing the error carries the record whole. While the record is owed no step is taken; an
    invocation that ends with it still owed names it in its answer; and it is written once, with what it was to say."""
    rig = Rig()
    answers = [dict(IDLE, state="stale", text="why it is let go", phase="parking", again=True, released=dict(NAME))]
    handed = scripted(rig, lambda r: answers.pop(0) if answers else IDLE)
    deaf_to(rig, lambda line: True)                               # nothing can be written: neither the stale line nor the answer
    with pytest.raises(fmod.LineLost) as lost:
        rig.invoke(request="r1")
    assert handed == [None] and json.dumps(NAME, sort_keys=True) in str(lost.value) and "why it is let go" in str(lost.value) and rig.lines == []
    assert [record[0] for record in rig.function.disposed] == [NAME] and rig.function.receipts == []
    deaf_to(rig, lambda line: "owner_receipt_stale" in line)      # the answer can be written again, the stale line still not
    with pytest.raises(fmod.LineLost):
        rig.invoke(request="r2")
    carried = json.loads(rig.lines[-1])["owner"]
    assert handed == [None] and carried["stale"] == [NAME] and carried["steps"] == 0 and len(rig.function.disposed) == 1      # no step while it is owed
    rig.function.log, since = rig.lines.append, len(rig.lines)
    done = rig.invoke(request="r3")
    assert handed == [None, None] and "stale" not in done and rig.function.disposed == [] and rig.function.receipts == [] and rig.exits == []
    assert [(line["owner_receipt_stale"], line["text"], line["request"]) for line in stale_lines(rig)] == [(NAME, "why it is let go", "r1")]
    assert "owner_receipt_stale" in rig.lines[since]              # before the invocation's first step


def test_two_holders_of_one_receipt_are_two_records_also_when_the_second_line_fails():
    """Point 6: the caller's copy is answered stale at its hand-in, the owner's own copy when the owner lets go of it.
    They are two records of one receipt; the second one's failed line does not merge it with the first."""
    rig = Rig()
    rig.function.receipts = [dict(NAME)]
    answers = [dict(IDLE, state="stale", text="the caller's copy", phase="parking", again=True),
               dict(IDLE, state="stale", text="the owner's own copy", phase="parking", again=True, released=dict(NAME))]
    handed = scripted(rig, lambda r: answers.pop(0) if answers else IDLE)
    deaf_to(rig, lambda line: "owner_receipt_stale" in line and "the owner's own copy" in line)
    with pytest.raises(fmod.LineLost):
        rig.invoke(request="r1")
    answer = json.loads(rig.lines[-1])["owner"]
    assert handed == [NAME, None] and answer["stale"] == [NAME, NAME] and rig.function.receipts == [] and [line["text"] for line in stale_lines(rig)] == ["the caller's copy"]
    assert [record[:2] for record in rig.function.disposed] == [(NAME, "the owner's own copy")]
    rig.function.log = rig.lines.append
    rig.invoke(request="r2")
    assert [(line["text"], line["request"]) for line in stale_lines(rig)] == [("the caller's copy", "r1"), ("the owner's own copy", "r1")] and rig.function.disposed == []


def test_a_record_whose_line_waits_behind_an_occupied_writer_fails_the_invocation_and_stays_owed(monkeypatch):
    rig = Rig()
    monkeypatch.setattr(fmod, "LOG_SECONDS", 0.01)
    answers = [dict(IDLE, state="stale", text="why", phase="parking", again=True, released=dict(NAME))]
    scripted(rig, lambda r: answers.pop(0) if answers else IDLE)
    rig.function.writer.acquire()                                 # a worker is writing and does not finish
    with pytest.raises(fmod.LineLost, match="the log's writer is occupied"):
        rig.invoke()
    assert len(rig.function.disposed) == 1 and rig.lines == []
    rig.function.writer.release()
    assert "stale" not in rig.invoke(request="r2") and len(stale_lines(rig)) == 1 and rig.function.disposed == []
