"""REQ-594 step 6 part 4 (b): the owner and the tasks it sees while an accepted stop completes (TC-REQ-594-79).

deploy/aws/lifecycle/owner.py as it is, on the owner suite's own world (backend/tests/test_req594_owner.py). The cases
are the contract's traces 29, 32 and 33 (the step 6 owner design, sections 4a.3 and 4a.6): an observation whose record is not
kept is handed back and never dropped; "recorded" is said only of what the state durably holds for that very stop; a
stop that is no longer the open one is answered "stale", never "recorded"; a receipt that is not whole is no
observation; and a stop completes only on a service that is empty. They are a file of their own because the owner's
suite is near the size a code file may have.
"""
import copy
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load_suite():
    spec = importlib.util.spec_from_file_location("owner_suite_for_seen", HERE / "test_req594_owner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite = load_suite()
owner, run, phase, bare, stopping_world, ARN = suite.owner, suite.run, suite.phase, suite.bare, suite.stopping_world, suite.ARN


def seeing():
    """(the world, the two): an accepted stop whose bound task has stopped, with two other tasks listed at once, so that
    no single task can be named. One that leaves the list is not yet shown as stopped."""
    w = stopping_world()
    w.stop_task()
    w.crowd_stops = False
    w.crowd = 2
    return w, list(w.others)


def handed_back(w, mode="conflict"):
    """The observation as the step hands it back when the write that records it is not kept."""
    w.save_mode = [mode]
    got = owner.step(w)
    assert got["state"] == "receipt-unsaved" and not got["again"]
    return got["receipt"]


def snapshot(w):
    return w.version, copy.deepcopy(w.state), list(w.calls)


def unchanged(w, before):
    return (w.version, w.state, w.calls) == before


@pytest.mark.parametrize("mode, kept", [("conflict", False), ("unknown-lost", False), ("raise", False), ("unknown-kept", True)])
def test_an_observation_whose_record_is_not_kept_is_handed_back_and_never_dropped(mode, kept):
    """Trace 29: the write that records two listed tasks is not confirmed, and both
    leave the list before the next call. The step hands the observation back as a receipt bound to the stop; handed in,
    it records both although neither is listed any more; asleep waits for each one's stopped reading, and then the app
    is brought up again. A lost condition is no proof that a seen task stopped."""
    w, (first, second) = seeing()
    calls = list(w.calls)
    receipt = handed_back(w, mode)
    assert receipt == {"stop": w.state["open"]["id"], "kind": "seen", "tasks": [first, second]} and w.calls == calls
    assert (w.state.get("affected") or []) == ([first, second] if kept else [])
    w.crowd = 0                                          # both leave the list, and are not shown as stopped yet
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "recorded" and got["again"] and "receipt" not in got and w.state["affected"] == [first, second]
    for _ in range(2):
        assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"      # neither is listed, neither reads as stopped: not asleep
    w.stopped += [first]
    assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"          # one of the two is not both
    w.stopped += [second]
    owner.step(w)
    assert phase(w) == "asleep" and bare(w.state["goal"]) == {"kind": "recover"} and w.state["done"][-1]["also_stopped"] == [first, second]
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 1 and w.state["goal"] is None


@pytest.mark.parametrize("mode", ["unknown-lost", "conflict", "raise"])
def test_a_hand_in_whose_write_is_not_applied_gives_the_observation_back_until_it_is_recorded(mode):
    """Trace 33: the hand-in's own write is not applied (no answer; a lost condition; a write that raises). Nothing is
    recorded, the very receipt comes back, as often as that happens; a fresh empty list never stands for it."""
    w, (first, second) = seeing()
    receipt = handed_back(w)
    w.crowd = 0
    for _ in range(2):
        w.save_mode, before = [mode], snapshot(w)
        got = owner.step(w, receipt=receipt)
        assert got["state"] == "receipt-unsaved" and got["receipt"] == receipt and not got["again"] and unchanged(w, before) and not w.state.get("affected")
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "recorded" and w.state["affected"] == [first, second]


def test_a_hand_in_whose_write_was_applied_and_not_answered_is_found_by_reading():
    w, (first, second) = seeing()
    receipt = handed_back(w)
    w.crowd = 0
    w.save_mode, version = ["unknown-kept"], w.version
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "recorded" and w.version == version + 1 and w.state["affected"] == [first, second]


@pytest.mark.parametrize("answers", ["raises", "shows no owner"])
@pytest.mark.parametrize("mode, kept", [("unknown-lost", False), ("unknown-kept", True)])
def test_a_hand_in_whose_read_back_fails_gives_the_observation_back(mode, kept, answers):
    """Unconfirmed is not recorded, also when the write was in fact kept: the next hand-in finds it by reading."""
    w, (first, second) = seeing()
    receipt = handed_back(w)
    w.crowd = 0
    real, reads = w.load, []

    def load():
        reads.append(1)
        if len(reads) == 2 and answers == "raises":      # the step's own read answers; the read-back does not
            raise owner.Unreadable("the table did not answer")
        return (None, None) if len(reads) == 2 else real()
    w.load, w.save_mode = load, [mode]
    got = owner.step(w, receipt=receipt)
    w.load = real
    assert len(reads) == 2 and got["state"] == "receipt-unsaved" and got["receipt"] == receipt and not got["again"]
    assert ("read back" in got["text"]) == (answers == "raises")
    assert (w.state.get("affected") or []) == ([first, second] if kept else [])
    version = w.version
    assert owner.step(w, receipt=receipt)["state"] == "recorded" and w.state["affected"] == [first, second] and w.version == version + (0 if kept else 1)


def test_an_observation_handed_in_again_is_recorded_and_writes_nothing():
    w, (first, second) = seeing()
    receipt = handed_back(w, "unknown-lost")
    assert owner.step(w, receipt=receipt)["state"] == "recorded"
    before = snapshot(w)
    for _ in range(3):
        got = owner.step(w, receipt=dict(receipt))
        assert got["state"] == "recorded" and got["again"] and unchanged(w, before)
    assert run(w)[1]["state"] == "pending" and w.state["affected"] == [first, second]      # and the stop goes on waiting for both


def test_a_second_observation_is_merged_into_the_same_stop_and_the_bound_task_is_never_added():
    w = stopping_world()                                 # the bound task still runs
    bound, stop = w.state["task"], w.state["open"]["id"]
    one, two, three = (ARN.format(n) for n in (701, 702, 703))
    seen = lambda *tasks: {"stop": stop, "kind": "seen", "tasks": list(tasks)}      # noqa: E731
    assert owner.step(w, receipt=seen(one, two))["state"] == "recorded" and w.state["affected"] == [one, two]
    assert owner.step(w, receipt=seen(two, three, two))["state"] == "recorded" and w.state["affected"] == [one, two, three]      # what is new, once; nothing removed
    version = w.version
    assert owner.step(w, receipt=seen(bound))["state"] == "recorded" and owner.step(w, receipt=seen(one, bound))["state"] == "recorded"
    assert w.version == version and w.state["affected"] == [one, two, three] and w.state["task"] == bound      # the bound task is not its own replacement
    four = ARN.format(704)
    assert owner.step(w, receipt=seen(bound, four, four))["state"] == "recorded" and w.state["affected"] == [one, two, three, four]      # named twice, added once
    w.stop_task()
    assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"      # each of them owes its own stopped reading, listed or not
    w.stopped += w.state["affected"]
    owner.step(w)
    assert phase(w) == "asleep" and len(w.state["done"][-1]["also_stopped"]) == 4 and bare(w.state["goal"]) == {"kind": "recover"}


def test_an_observation_for_a_stop_that_is_not_the_open_accepted_one_is_stale_and_never_recorded():
    """Trace 33: nothing is written, and the answer is not "recorded": its caller lets go of it with that answer in its
    own record. A stop that completed with each task read as stopped is the one case that is recorded."""
    w, (first, second) = seeing()
    stop = w.state["open"]["id"]

    def stale(receipt, why):
        before = snapshot(w)
        got = owner.step(w, receipt=receipt)
        assert got["state"] == "stale" and why in got["text"] and "not recorded" in got["text"] and "receipt" not in got and unchanged(w, before), got
        return got
    stale({"stop": "another-stop", "kind": "seen", "tasks": [first]}, "no accepted stop with that id is the open operation")
    w.state["open"]["outcome"] = "unknown"               # the id is there, and the operation is not an ACCEPTED stop
    stale({"stop": stop, "kind": "seen", "tasks": [first]}, "no accepted stop with that id")
    w.state["open"].update(outcome="accepted", count=1)  # nor is an accepted start
    stale({"stop": stop, "kind": "seen", "tasks": [first]}, "no accepted stop with that id")
    w.state["open"].update(count=0, kind="gate")
    stale({"stop": stop, "kind": "seen", "tasks": [first]}, "no accepted stop with that id")
    w.state["open"]["kind"] = "scale"
    assert owner.step(w)["state"] == "progress" and w.state["affected"] == [first, second]      # the stop itself goes on, and completes
    w.crowd = 0
    w.stopped += [first, second]
    owner.step(w)
    assert phase(w) == "asleep" and w.state["open"] is None
    before = snapshot(w)                                 # complete: what it read as stopped is recorded for it, what it did not read is stale
    got = owner.step(w, receipt={"stop": stop, "kind": "seen", "tasks": [second, first]})
    assert got["state"] == "recorded" and "complete" in got["text"] and unchanged(w, before)
    other = ARN.format(777)
    got = stale({"stop": stop, "kind": "seen", "tasks": [first, other]}, "that stop is complete")
    assert other in got["text"] and first not in got["text"]
    stale({"stop": "another-stop", "kind": "seen", "tasks": [first]}, "no accepted stop with that id")      # another stop's entry reconciles nothing
    w.state["done"][-1]["what"] = "started"              # an entry of another kind with that id reconciles nothing
    stale({"stop": stop, "kind": "seen", "tasks": [first]}, "no accepted stop with that id")


NOT_WHOLE = {
    "no list": lambda r: r.pop("tasks"), "an empty list": lambda r: r.update(tasks=[]), "a text for a list": lambda r: r.update(tasks=r["tasks"][0]),
    "a tuple for a list": lambda r: r.update(tasks=tuple(r["tasks"])), "an empty identity": lambda r: r.update(tasks=r["tasks"] + [""]),
    "an identity that is no text": lambda r: r.update(tasks=r["tasks"] + [7]), "another kind": lambda r: r.update(kind="scale"), "no kind": lambda r: r.pop("kind"),
    "no stop": lambda r: r.pop("stop"), "an empty stop": lambda r: r.update(stop=""), "a stop that is no text": lambda r: r.update(stop=7),
    "a member too many": lambda r: r.update(op="op1"),
}


@pytest.mark.parametrize("what", sorted(NOT_WHOLE))
def test_a_receipt_that_is_not_a_whole_observation_is_no_observation(what):
    """Trace 33: the call stops, nothing is written, the receipt stays with the caller. A missing, an empty or a
    malformed list is never an observation of no task."""
    w, _ = seeing()
    receipt = handed_back(w)
    NOT_WHOLE[what](receipt)
    before = snapshot(w)
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "stopped" and "does not read as an observation" in got["text"] and got["receipt"] == receipt and unchanged(w, before), got
    assert not w.state.get("affected") and not got["again"]


def test_the_shape_of_an_observation_is_checked_by_one_function():
    whole = {"stop": "op7", "kind": "seen", "tasks": [ARN.format(1), ARN.format(2)]}
    assert owner.seen_receipt(whole) is True and owner.seen_receipt(dict(whole, tasks=[ARN.format(1)])) is True
    for what, spoil in NOT_WHOLE.items():
        receipt = copy.deepcopy(whole)
        spoil(receipt)
        assert owner.seen_receipt(receipt) is False, what
    for other in (None, ["stop", "kind", "tasks"], "stop", 7, {"op": "op7", "kind": "scale", "outcome": "accepted", "detail": "x"}, {"claim": "c", "outcome": "accepted", "detail": "/change/C1"}):
        assert owner.seen_receipt(other) is False, other


@pytest.mark.parametrize("receipt", [["stop"], "stop", 7, ("seen",)])
def test_what_is_no_receipt_at_all_is_not_handed_in(receipt):
    w, _ = seeing()
    before = snapshot(w)
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "stopped" and "is no receipt" in got["text"] and got["receipt"] == receipt and unchanged(w, before), got


def test_a_stopped_task_that_is_still_listed_keeps_an_accepted_stop_pending():
    """Trace 32: the completion rests on the same empty service as every start."""
    w = stopping_world()
    bound = w.state["task"]
    w.stop_task()
    w.lagging = [bound]                                  # it reads STOPPED, every count is 0, and the service still lists it
    for _ in range(3):
        got = run(w)[1]
        assert got["state"] == "pending" and "1 listed" in got["text"] and phase(w) == "stopping" and not w.state.get("affected")
    w.lagging = []
    run(w)
    assert phase(w) == "asleep" and w.state["goal"] is None


def test_a_recorded_task_that_reads_stopped_and_is_still_listed_keeps_the_stop_pending_too():
    w = stopping_world()
    w.stop_task()
    w.crowd = 1                                          # another task is listed, and runs
    (other,) = w.others
    assert owner.step(w)["state"] == "progress" and w.state["affected"] == [other]
    w.crowd = 0                                          # it goes and reads STOPPED, and the service still lists it
    w.lagging = [other]
    assert other in w.stopped
    for _ in range(3):
        got = run(w)[1]
        assert got["state"] == "pending" and "read as stopped" in got["text"] and "1 listed" in got["text"] and phase(w) == "stopping"
    w.lagging = []
    owner.step(w)
    assert phase(w) == "asleep" and bare(w.state["goal"]) == {"kind": "recover"} and w.state["done"][-1]["also_stopped"] == [other]
