"""REQ-594 step 6 part 4 (b): the owner and a receipt of the task count whose operation is not there, or whose save is
not confirmed (TC-REQ-594-79).

deploy/aws/lifecycle/owner.py as it is, on the owner suite's own world (backend/tests/test_req594_owner.py). The cases
are the contract's traces 34 and 35 (the step 6 owner design, I3 and section 4a.1). That an operation is not in the state at one reading is no evidence that it never
will be: the write that journals it can be unanswered and still land. So "stale" is said of it only behind a fence, and
the call that journalled it lets go of what it knows only behind the same fence. And after a save that is not confirmed
the state read back is asked the same question as at entry: another recorded answer is never the receipt's. The
two cases of a back intent around a late refusal are kept here, beside the walk, in v .17's protocol (the
way back begins with a leave, a halt ends its goal and a retry takes it up). They are a file of their own because the
owner's suite is near the size a code file may have.
"""
import copy
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load_suite():
    spec = importlib.util.spec_from_file_location("owner_suite_for_late", HERE / "test_req594_owner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite = load_suite()
owner, run, phase, asleep_world, waiting_world, stopping_world = suite.owner, suite.run, suite.phase, suite.asleep_world, suite.waiting_world, suite.stopping_world
unanswered, late = suite.unanswered, suite.late
NEVER, FENCED = "task count never launched", "none can appear any more"
BAD = ["unknown-lost", "conflict", "raise"]             # a write that is not confirmed and did not apply


class Held:
    """The world's store with ONE write on its way: the first write that journals a change of the task count is not
    answered and not applied. arrive() delivers it: like every conditional write it applies only while the item is
    still at the version it was conditional on."""

    def __init__(self, w):
        self.real, self.write = w.save, None
        w.save = self.save

    def save(self, version, state):
        if self.write is None and (state.get("open") or {}).get("outcome") == "dispatching":
            self.write = (version, copy.deepcopy(state))
            return "unknown"
        return self.real(version, state)

    def arrive(self):
        return self.real(*self.write)

    @property
    def op(self):
        return self.write[1]["open"]["id"]


def journalling(count, saves=(), blind=False):
    """(the world, its held write, what the step answered, the world before the step): a start (count 1) from asleep
    with a wake latched, or the stop (count 0) at the wait's end, whose journalling write is not answered and stays on
    its way. `saves` are the answers of the writes the step makes after it; `blind` makes its read-back fail."""
    if count == 1:
        w = asleep_world()
        w.want["wake"] = 1
        assert owner.step(w)["state"] == "latched"
    else:
        w = waiting_world()
        w.clock += 121
    before, held, real, reads = (w.version, copy.deepcopy(w.state)), Held(w), w.load, []

    def load():
        reads.append(1)
        if blind and len(reads) == 2:
            raise owner.Unreadable("the read-back did not answer")
        return real()
    w.load, w.save_mode = load, list(saves)
    got = owner.step(w)
    w.load = real
    assert held.write is not None and held.write[0] == before[0] and ("scale", count) not in w.calls and not got["again"] and not w.save_mode
    return w, held, got, before


def never_sent(held):
    return {"op": held.op, "kind": "scale", "outcome": "unsent", "detail": "never sent by its caller"}


def known(w, op):
    """Whether the state knows the operation at all: open, or among its completed entries."""
    return (w.state.get("open") or {}).get("id") == op or any(d.get("op") == op for d in w.state["done"])


def goes_on(w, count):
    """The change is still to do, and is then made ONCE, as a new operation."""
    run(w)
    run(w)
    assert phase(w) == ("awake" if count == 1 else "asleep") and w.calls.count(("scale", count)) == 1


@pytest.mark.parametrize("count", [0, 1])
@pytest.mark.parametrize("saves, closed", [((), True), (("unknown-kept",), True)] + [((bad,), False) for bad in BAD])
def test_a_journalling_write_that_is_not_answered_is_closed_or_fenced_before_the_call_lets_go(count, saves, closed):
    """Trace 34, inside the journalling call (the hole that was on main): its write is not answered. Either the
    never-launched closing is written, or, when it is not and the state reads back without the operation, the state is
    written again at the version read. After either the call owes nothing, and the journalling write, delivered late,
    is refused by its condition: the operation never appears."""
    w, held, got, (version, state) = journalling(count, saves)
    assert got["state"] == "store-unknown" and "receipt" not in got and "nothing was sent" in got["text"]
    assert w.version == version + 1 and w.state["open"] is None and phase(w) == state["phase"]
    if closed:
        assert (w.state["done"][-1]["what"], w.state["done"][-1]["op"]) == (NEVER, held.op)
    else:
        assert w.state == state and not known(w, held.op)       # the fence: the state as it was, one version further
    assert held.arrive() == "conflict" and w.version == version + 1 and (w.state["open"] or {}).get("id") != held.op
    goes_on(w, count)


@pytest.mark.parametrize("count", [0, 1])
@pytest.mark.parametrize("fence", BAD + ["unknown-kept"])
def test_a_fence_that_is_not_confirmed_hands_the_never_sent_receipt_back_and_stale_is_said_only_behind_one(count, fence):
    """Trace 34: the closing cannot be written, the state reads back without the operation, and the fence is not
    confirmed either. Nothing is known for certain, so the call hands back the receipt that says it sent nothing. Handed
    in while the operation is still not there, it is fenced again, and only then called stale; the journalling write
    is dead from then on."""
    w, held, got, (version, state) = journalling(count, ("unknown-lost", fence))
    receipt = never_sent(held)
    assert got["state"] == "receipt-unsaved" and got["receipt"] == receipt and "nothing was sent" in got["text"] and w.state == state
    judged = owner.step(w, receipt=receipt)
    assert judged["state"] == "stale" and FENCED in judged["text"] and "receipt" not in judged and judged["again"]
    assert w.state == state and w.version == version + (2 if fence == "unknown-kept" else 1) and not known(w, held.op)
    assert held.arrive() == "conflict" and not known(w, held.op)
    goes_on(w, count)


@pytest.mark.parametrize("count", [0, 1])
def test_a_journalling_write_that_lands_after_all_is_closed_by_its_never_sent_receipt(count):
    """Trace 34: the write that nobody answered arrives while its caller holds the receipt. The operation is then
    there as journalled, and reads as maybe sent; the receipt closes it as never launched, and the change is made
    afterwards, once."""
    w, held, got, (version, state) = journalling(count, ("unknown-lost", "unknown-lost"))
    receipt = got["receipt"]
    assert held.arrive() == "ok" and w.state["open"]["id"] == held.op and w.state["open"]["outcome"] == "dispatching"
    assert owner.step(w)["state"] == "unresolved" and ("scale", count) not in w.calls        # journalled, no receipt: it may have been sent
    handed = owner.step(w, receipt=receipt)
    assert handed["state"] == "recorded" and w.state["open"] is None and phase(w) == state["phase"]
    assert (w.state["done"][-1]["what"], w.state["done"][-1]["op"]) == (NEVER, held.op) and ("scale", count) not in w.calls
    assert owner.step(w, receipt=receipt)["state"] == "recorded"                             # held by the entry it made
    goes_on(w, count)


def test_a_fence_that_loses_to_the_journalling_write_gives_the_receipt_back_and_the_receipt_then_closes_it():
    """Trace 34, a delayed claim: the hand-in reads the state without the operation, and the journalling
    write lands before the fence. The fence loses its condition, so the answer is not stale: the receipt is given
    back, and at its next hand-in it closes the operation that is there now."""
    w, held, got, _ = journalling(1, ("unknown-lost", "unknown-lost"))
    receipt, real = got["receipt"], w.load

    def read_and_then_it_lands():
        read = real()
        w.load = real
        assert held.arrive() == "ok"
        return read
    w.load = read_and_then_it_lands
    judged = owner.step(w, receipt=receipt)
    assert judged["state"] == "receipt-unsaved" and judged["receipt"] == receipt and "conflict" in judged["text"]
    assert w.state["open"]["id"] == held.op and w.state["open"]["outcome"] == "dispatching"
    assert owner.step(w, receipt=receipt)["state"] == "recorded" and w.state["open"] is None and w.state["done"][-1]["what"] == NEVER
    goes_on(w, 1)


def test_a_read_back_that_fails_gives_the_never_sent_receipt_back():
    """Trace 34: the closing is not confirmed and the state cannot be read back. The call says what it knows and hands
    the receipt back; nothing is concluded from a reading that was not made."""
    w, held, got, (version, state) = journalling(1, ("unknown-lost",), blind=True)
    assert got["state"] == "receipt-unsaved" and got["receipt"] == never_sent(held) and (w.version, w.state) == (version, state)
    judged = owner.step(w, receipt=got["receipt"])
    assert judged["state"] == "stale" and FENCED in judged["text"] and held.arrive() == "conflict" and not known(w, held.op)


def test_the_fence_is_the_state_read_back_at_the_version_read_back():
    """Section 4a.1: the fence is the normal conditional save of the exact state just
    read. Another writer changed the state between the call's first read and its read-back, without the operation:
    the fence is made at the version read back and keeps that writer's change."""
    w = asleep_world()
    w.want["wake"] = 1
    assert owner.step(w)["state"] == "latched"
    held, real, reads = Held(w), w.load, []

    def load():                                          # at the read-back another writer has latched a later wake
        reads.append(1)
        if len(reads) == 2:
            w.state["wake"]["pending"], w.version = 7, w.version + 1
        return real()
    w.load, w.save_mode = load, ["unknown-lost"]
    got = owner.step(w)
    w.load = real
    assert got["state"] == "store-unknown" and "receipt" not in got and len(reads) == 2
    assert w.version == held.write[0] + 2 and w.state["wake"]["pending"] == 7 and not known(w, held.op) and held.arrive() == "conflict"


def test_an_owner_that_is_not_there_at_the_read_back_is_not_made_for_a_fence():
    """A missing owner is not an owner to recreate. The receipt goes back, and nothing is written."""
    w = unanswered(1)
    receipt, real, reads, saves = late(w, "accepted"), w.load, [], []
    w.load = lambda: (reads.append(1), (None, None) if len(reads) == 2 else real())[1]
    save = w.save
    w.save = lambda version, state: (saves.append(version), save(version, state))[1]
    w.save_mode = ["unknown-lost"]
    got = owner.step(w, receipt=receipt)
    w.load = real
    assert got["state"] == "receipt-unsaved" and got["receipt"] == receipt and "not there as read" in got["text"] and len(reads) == 2 and len(saves) == 1
    assert owner.step(w, receipt=receipt)["state"] == "recorded" and w.state["open"]["outcome"] == "accepted"


@pytest.mark.parametrize("mode", BAD + ["unknown-kept"])
def test_a_receipt_for_an_operation_that_is_not_there_is_given_back_until_a_fence_is_confirmed(mode):
    """Section 4a.1: a receipt for an operation the state does not know is not stale on one reading. With the fence
    not confirmed it goes back to its caller, whatever it says; with the fence confirmed it is stale, on that record."""
    w = unanswered(1)
    stray, version, state = dict(late(w, "accepted"), op="another-operation"), w.version, copy.deepcopy(w.state)
    w.save_mode = [mode]
    got = owner.step(w, receipt=stray)
    assert got["state"] == "receipt-unsaved" and got["receipt"] == stray and "could not be written" in got["text"] and not got["again"]
    assert (w.version, w.state) == (version + (mode == "unknown-kept"), state)
    judged = owner.step(w, receipt=stray)
    assert judged["state"] == "stale" and FENCED in judged["text"] and w.state == state and w.state["open"]["outcome"] == "unknown"


def moved_at_the_read_back(w, other):
    """Make the world's SECOND read of a call show a state in which `other`, another receipt of the open operation,
    was recorded meanwhile; the reads made, to be counted."""
    real, reads = w.load, []

    def load():
        reads.append(1)
        if len(reads) == 2:
            w.state, w.version = owner.with_receipt(w.state, other, w.clock), w.version + 1
            assert w.state is not None
        return real()
    w.load = load
    return reads


@pytest.mark.parametrize("incoming, meanwhile, journalled, holds", [
    ("refused", "accepted", False, "its operation is recorded as accepted"), ("accepted", "refused", False, "its operation is closed (task count refused)"),
    ("unknown", "accepted", True, "its operation is recorded as accepted"), ("unsent", "unknown", True, "its operation is recorded as unknown")])
def test_a_read_back_that_holds_another_answer_never_makes_the_receipt_recorded(incoming, meanwhile, journalled, holds):
    """Trace 35: the receipt's save is not confirmed, and the state read back holds
    ANOTHER answer for its operation. That is not this receipt: stale, with what the state holds, and nothing written;
    an accepted operation keeps its outcome."""
    w = unanswered(1)
    if journalled:
        w.state["open"]["outcome"] = "dispatching"       # journalled, and no receipt recorded yet
    receipt, other = late(w, incoming), late(w, meanwhile)
    reads, calls = moved_at_the_read_back(w, other), list(w.calls)
    w.save_mode = ["unknown-lost"]
    got = owner.step(w, receipt=receipt)
    version, state = w.version, copy.deepcopy(w.state)
    assert got["state"] == "stale" and holds in got["text"] and "receipt" not in got and len(reads) == 2 and w.calls == calls
    assert owner.standing(state, receipt) == ("stale", holds) and owner.standing(state, other)[0] == "recorded"
    assert owner.step(w, receipt=receipt)["state"] == "stale" and (w.version, w.state) == (version, state)      # and again, with nothing written


def test_a_read_back_that_holds_this_very_answer_is_the_receipt():
    """Trace 35, the control: the same answer was recorded meanwhile. It is in the state: recorded."""
    w = unanswered(1)
    receipt = late(w, "accepted")
    reads = moved_at_the_read_back(w, receipt)
    w.save_mode = ["unknown-lost"]
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "recorded" and "already: its operation is recorded as accepted" in got["text"] and len(reads) == 2 and w.state["open"]["outcome"] == "accepted"


def test_the_call_that_sent_a_change_hands_its_receipt_back_when_the_state_read_back_holds_another_answer():
    """Trace 35, inside the call that made the receipt: what the service answered is not dropped and not called
    recorded because the operation shows another answer; the caller gets the receipt, and its hand-in says stale."""
    w = waiting_world()
    w.clock += 121
    w.scale_mode, w.save_mode = ["lost-applied"], ["ok", "unknown-lost"]
    real, reads = w.load, []

    def load():                                          # at the read-back the operation shows an acceptance somebody recorded
        reads.append(1)
        if len(reads) == 2:
            w.state, w.version = owner.with_receipt(w.state, late(w, "accepted"), w.clock), w.version + 1
        return real()
    w.load = load
    got = owner.step(w)
    w.load = real
    assert got["state"] == "receipt-unsaved" and got["receipt"]["outcome"] == "unknown" and "its operation is recorded as accepted" in got["text"]
    assert w.state["open"]["outcome"] == "accepted" and w.calls.count(("scale", 0)) == 1
    judged = owner.step(w, receipt=got["receipt"])
    assert judged["state"] == "stale" and "receipt" not in judged and w.state["open"]["outcome"] == "accepted"
    run(w)
    assert phase(w) == "asleep" and w.calls.count(("scale", 0)) == 1


def retry(w, seq, leave_seq):
    """The edge tool's retry R of the leave L under way (4b, v .17, rule 9)."""
    w.want["route"] = {"kind": "retry", "seq": seq, "epoch": "e1", "gen": w.state["route_gen"], "leave": leave_seq, "old": False}


def test_a_leave_written_while_a_start_had_no_answer_is_latched_and_a_retry_takes_it_up_after_the_late_refusal():
    """The first back case, in v .17: a route intent is a write before the task
    count's barrier, so the leave is latched at once although the start has no answer. The late refusal halts
    (count-refused) and ends the goal; nothing takes it up by itself, and a retry under leaving starts the app."""
    w = unanswered(1, applied=False)
    suite.leave(w, 5)
    assert owner.step(w)["state"] == "progress" and phase(w) == "unresolved" and w.state["route"] == "leaving" and w.state["leave_seen"] == 5
    assert owner.step(w, receipt=late(w, "refused", "ServiceNotActiveException"))["state"] == "recorded" and phase(w) == "halted"
    assert w.state["halt"]["kind"] == "count-refused" and w.state["halt"]["count"] == 1 and w.state["goal"] is None and w.state["leaving"]["seq"] == 5
    run(w)
    assert phase(w) == "halted" and w.calls.count(("scale", 1)) == 1
    retry(w, 6, 5)
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 5 and w.state["retry_seen"] == 6 and w.calls.count(("scale", 1)) == 2


def test_a_leave_whose_start_was_refused_late_is_not_tried_again_by_itself():
    """Its second, in v .17: the leave's way up began with a start that the service then refused, late. Nothing sends
    that start again; a newer leave is only seen (the return under way keeps its own leave), and a retry of the leave
    under way takes it up."""
    w = asleep_world()
    w.scale_mode = ["lost-not-applied"]
    suite.leave(w, 5)
    run(w)
    assert phase(w) == "unresolved" and w.state["route"] == "leaving" and w.state["leave_seen"] == 5
    assert owner.step(w, receipt=late(w, "refused", "ServiceNotActiveException"))["state"] == "recorded"
    run(w)
    assert phase(w) == "halted" and w.state["goal"] is None and w.calls.count(("scale", 1)) == 1
    suite.leave(w, 6)
    run(w)
    assert phase(w) == "halted" and w.state["leave_seen"] == 6 and w.state["leaving"]["seq"] == 5 and w.calls.count(("scale", 1)) == 1
    retry(w, 7, 5)
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 5 and w.calls.count(("scale", 1)) == 2


# --- a receipt of the NAME that the mover does not record (the contract's v .12, section 4a.1, traces 38 and 39) ---
NAME = {"claim": "c" * 32, "outcome": "refused", "detail": "never sent by its caller"}
NOT_THERE = {"where": "absent", "outcome": None, "id": None}


def says(state, **more):
    """A mover that answers every call with one result, as origin_mover.step gives it."""
    return lambda want, given: {"state": state, "text": "the mover's words", **more}


@pytest.mark.parametrize("seen, words", [(NOT_THERE, "that claim is not in the journal, and it can no longer be written"),
                                         ({"where": "open", "outcome": "accepted", "id": "/change/C0001"}, "the journal holds accepted for that claim"),
                                         ({"where": "closed", "outcome": "refused: AccessDenied", "id": None}, "that claim is closed in the journal (refused: AccessDenied)")])
def test_a_callers_name_receipt_is_let_go_only_behind_the_owners_fence_and_for_the_actual_reason(seen, words):
    """Trace 38: the mover cannot take the receipt and says what the
    journal as read holds for its claim. The owner writes its state again, as read, before it lets go; the answer is
    stale, never recorded, and says what is true: absence only where the claim is absent."""
    w = suite.World()
    w.mover = says("stopped", journal=seen)
    version, state = w.version, copy.deepcopy(w.state)
    got = owner.step(w, receipt=NAME)
    assert got["state"] == "stale" and words in got["text"] and "receipt" not in got and "released" not in got and got["again"]
    assert (w.version, w.state) == (version + 1, owner.route_state(state))  # the fence: the state as read (4b's members by the migration), one version further
    assert ("can no longer be written" in got["text"]) == (seen is NOT_THERE)


@pytest.mark.parametrize("mode", BAD + ["unknown-kept"])
def test_a_name_receipt_stays_with_its_caller_while_the_owners_fence_is_not_confirmed(mode):
    w = suite.World()
    w.mover, w.save_mode = says("stopped", journal=NOT_THERE), [mode]
    got = owner.step(w, receipt=NAME)
    assert got["state"] == "receipt-unsaved" and got["receipt"] == NAME and not got["again"]
    assert owner.step(w, receipt=NAME)["state"] == "stale"


@pytest.mark.parametrize("answer", [says("stopped"), says("stopped", journal="open"), says("stopped", journal={"where": "somewhere"}),
                                    says("pending", journal=NOT_THERE), says("unresolved", claim="c" * 32)])
def test_a_name_receipt_is_kept_when_the_movers_answer_is_no_reading_of_the_journal_for_it(answer):
    """No evidence either way: the journal was not read, or the answer does not say what it holds for that claim. Nothing
    is written and the receipt stays with its caller."""
    w = suite.World()
    w.mover = answer
    version, state = w.version, copy.deepcopy(w.state)
    got = owner.step(w, receipt=NAME)
    assert got["state"] == "receipt-unsaved" and got["receipt"] == NAME and (w.version, w.state) == (version, state)


def test_the_movers_void_is_passed_on_as_stale_and_recorded_is_said_only_when_the_mover_said_it():
    w = suite.World()
    version = w.version
    w.mover = says("void", journal=NOT_THERE)
    got = owner.step(w, receipt=NAME)
    assert got["state"] == "stale" and "can no longer be written" in got["text"] and w.version == version      # the mover's own fence settled it
    w.mover = says("recorded")
    assert owner.step(w, receipt=NAME)["state"] == "recorded" and w.version == version


@pytest.mark.parametrize("said", ["stopped", "void"])
def test_a_held_receipt_that_the_mover_does_not_record_is_released_as_stale_by_the_write_that_clears_it(said):
    """Trace 39: `held` is cleared by the paired write; the step answers stale and carries the receipt under released,
    for a caller that may never have seen it. While that write is not confirmed the receipt stays held."""
    w = suite.World()
    w.state["held"] = dict(NAME)
    w.mover, w.save_mode = says(said, journal=NOT_THERE), ["conflict"]
    kept = owner.step(w)
    assert kept["state"] == "receipt-unsaved" and kept["receipt"] == NAME and w.state["held"] == NAME
    got = owner.step(w)
    assert got["state"] == "stale" and got["released"] == NAME and "receipt" not in got and w.state["held"] is None
    w.state["held"] = dict(NAME)
    w.mover = says("recorded")
    recorded = owner.step(w)
    assert recorded["state"] == "recorded" and "released" not in recorded and w.state["held"] is None


# --- the REAL mover on a journal that is not its whole journal (the contract's v .13, trace 40: no fact of such a reading may reach the owner's letting go) ---
def load_names():
    spec = importlib.util.spec_from_file_location("mover_suite_for_late", HERE / "test_req594_origin_mover.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


names = load_names()


@pytest.mark.parametrize("own", [False, True])
def test_the_real_mover_on_a_journal_that_is_not_whole_gives_the_owner_nothing_to_let_go_on(own):
    """The journal as the mover reads it at the hand-in is not this mover's whole journal. Its answer carries no
    reading for the claim, so the owner writes no fence, clears nothing and gives the receipt back: its caller's, and
    one it holds itself. On the whole journal the same hand-in is let go as stale."""
    j, held, got, (version, journal, sent) = names.claiming(["unknown-lost"])
    receipt = got["receipt"]
    w = suite.World()
    w.mover = lambda want, given: names.mover.step(j, want, receipt=given, proof="insync")
    if own:
        w.state["held"] = dict(receipt)
    j.journal = {k: v for k, v in journal.items() if k != "owner"}
    before = (w.version, copy.deepcopy(w.state), j.version, j.saves)
    kept = owner.step(w) if own else owner.step(w, receipt=receipt)
    assert kept["state"] == "receipt-unsaved" and kept["receipt"] == receipt and "released" not in kept and "the journal was not read for it" in kept["text"]
    assert (w.version, w.state, j.version, j.saves) == before
    j.journal = journal
    got = owner.step(w) if own else owner.step(w, receipt=receipt)
    assert got["state"] == "stale" and "can no longer be written" in got["text"] and (got.get("released") == receipt) == own and w.state.get("held") is None


@pytest.mark.parametrize("own", [False, True])
def test_the_real_movers_read_back_of_another_journal_reaches_the_owner_as_a_receipt_to_keep(own):
    """The read-back: the receipt's write is not answered and the journal read back is another hand-over's for the same
    zone and name. The mover gives the receipt back with no reading for its claim; the owner keeps it and writes
    nothing, and nothing is written into that other journal."""
    j = names.unanswered()
    receipt = {"claim": j.journal["open"]["claim"], "outcome": "accepted", "detail": "/change/C0001"}
    w = suite.World()
    w.mover = lambda want, given: names.mover.step(j, want, receipt=given, proof="insync")
    if own:
        w.state["held"] = dict(receipt)
    reads = names.moved_at_the_read_back(j, names.another_hand_over)
    j.save_mode = ["unknown-lost"]
    before = (w.version, copy.deepcopy(w.state))
    kept = owner.step(w) if own else owner.step(w, receipt=receipt)
    assert kept["state"] == "receipt-unsaved" and kept["receipt"] == receipt and "released" not in kept and len(reads) == 2
    assert (w.version, w.state) == before and (j.journal["owner"], j.journal["open"]["outcome"]) == (names.NINE, "unanswered")
