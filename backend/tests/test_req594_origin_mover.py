"""REQ-594 clause 6, step 6 part 2: the origin name's mover (deploy/aws/lifecycle/origin_mover.py), TC-REQ-594-71.

The module is loaded as it is. Its env is a world: Route 53 (a listing that shows a change as soon as it is applied,
name servers that follow when told, requests that can be answered, lost after applying, lost before applying, refused,
or applied late), the journal's store with its condition, and the hand-over mark.
"""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAME, ZONE = "origin.app.testrobin.ai.", "Z0123456789EXAMPLE001"
SETUP = '"v=1 rev=0 owner=setup-04b930b44f77aeb0 mode=parked target=none"'
IP, IP2 = "18.117.5.9", "3.14.15.92"


def load():
    spec = importlib.util.spec_from_file_location("origin_mover", ROOT / "deploy" / "aws" / "lifecycle" / "origin_mover.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mover = load()


class World:
    zone, name = ZONE, NAME

    def __init__(self):
        self.sets = mover.pair(NAME, SETUP, None)      # what Route 53 holds (its listing shows it at once)
        self.ns = [copy.deepcopy(self.sets) for _ in range(4)]   # what each name server gives
        self.version, self.journal, self.mark = None, None, None
        self.send_mode = "ok"       # ok | lost-applied | lost-not-applied | late (applied by self.land()) | refused
        self.status = "INSYNC"      # what get-change answers
        self.save_mode = []         # per save, popped: ok | conflict | unknown-kept | unknown-lost
        self.mark_mode = "ok"       # ok | unknown-made | unknown-not-made
        self.sent, self.saves, self.ids, self.clock, self.pending_batch = [], 0, 0, 0, None
        self.follow = True          # name servers follow Route 53 at once

    # the store
    def load(self):
        return self.version, copy.deepcopy(self.journal)

    def save(self, version, journal):
        self.saves += 1
        mode = self.save_mode.pop(0) if self.save_mode else "ok"
        if mode == "conflict" or version != self.version:
            return "conflict"
        if mode == "unknown-lost":
            return "unknown"
        json.dumps(journal)                            # the journal must be plain data
        self.version, self.journal = (version or 0) + 1, copy.deepcopy(journal)
        return "unknown" if mode == "unknown-kept" else "ok"

    # Route 53
    def listing(self):
        return copy.deepcopy(self.sets)

    def servers(self):
        return [{"TXT": [s["ResourceRecords"][0]["Value"] for s in one if s["Type"] == "TXT"],
                 "A": [s["ResourceRecords"][0]["Value"] for s in one if s["Type"] == "A"]} if one is not None else {"TXT": None, "A": None}
                for one in self.ns]

    def apply(self, batch):
        deletes = [c["ResourceRecordSet"] for c in batch["Changes"] if c["Action"] == "DELETE"]
        creates = [c["ResourceRecordSet"] for c in batch["Changes"] if c["Action"] == "CREATE"]
        if sorted(deletes, key=json.dumps) != sorted(self.sets, key=json.dumps):
            return False                               # the batch deletes exactly what is there, or nothing happens
        self.sets = copy.deepcopy(creates)
        if self.follow:
            self.propagate()
        return True

    def propagate(self):
        self.ns = [copy.deepcopy(self.sets) for _ in range(4)]

    def land(self):
        return self.apply(self.pending_batch)

    def send(self, batch):
        self.sent.append(copy.deepcopy(batch))
        if self.send_mode == "refused":
            return "refused", "InvalidChangeBatch"
        if self.send_mode == "late":
            self.pending_batch = batch
            return "unknown", "TimeoutExpired"
        if self.send_mode == "lost-not-applied":
            return "unknown", "TimeoutExpired"
        if not self.apply(batch):
            return "refused", "InvalidChangeBatch"
        return ("unknown", "TimeoutExpired") if self.send_mode == "lost-applied" else ("accepted", f"/change/C{len(self.sent):04d}")

    def change_status(self, change):
        return self.status

    # the mark
    def mark_read(self):
        return self.mark

    def mark_create(self, value):
        if self.mark is not None:
            return "exists"
        if self.mark_mode != "unknown-not-made":
            self.mark = value
        return "created" if self.mark_mode == "ok" else "unknown"

    def new_id(self):
        self.ids += 1
        return f"{self.ids:032x}"

    def now(self):
        self.clock += 1
        return f"t{self.clock}"

    def run(self, want, limit=12):
        """Call step until it says done or something that is not progress; the states it went through."""
        seen = []
        for _ in range(limit):
            seen.append(mover.step(self, want)["state"])
            if seen[-1] not in ("prepared", "marked", "sent", "retry", "pending", "recorded") and not (seen[-1] == "settled" and want is not None) \
                    or seen[-2:] == ["pending", "pending"]:
                break
        return seen

    def txt(self):
        return [s["ResourceRecords"][0]["Value"] for s in self.sets if s["Type"] == "TXT"][0]


@pytest.fixture
def world():
    return World()


OWNER = f"{1:032x}"


def test_the_hand_over_then_live_then_parked_each_step_in_its_own_call(world):
    assert world.run(("live", IP)) == ["prepared", "marked", "sent", "done"]
    assert world.mark == OWNER and world.journal["handover"]["setup"] == SETUP and world.journal["owner"] == OWNER
    assert world.sets == mover.pair(NAME, f'"v=1 rev=1 owner={OWNER} mode=live target={IP}"', IP)
    first = world.sent[0]
    assert first["Comment"] == f"REQ-594 origin mover {OWNER} change 1 claim {2:032x}"
    assert [(c["Action"], c["ResourceRecordSet"]["Type"]) for c in first["Changes"]] == [("DELETE", "TXT"), ("CREATE", "A"), ("CREATE", "TXT")]
    assert first["Changes"][0]["ResourceRecordSet"] == mover.pair(NAME, SETUP, None)[0]          # the exact setup value
    assert all(c["ResourceRecordSet"]["TTL"] == 60 for c in first["Changes"])
    assert world.run(("parked", None)) == ["sent", "done"]
    assert world.sets == mover.pair(NAME, f'"v=1 rev=2 owner={OWNER} mode=parked target=none"', None)
    assert [c["Action"] for c in world.sent[1]["Changes"]] == ["DELETE", "DELETE", "CREATE"]     # both sets read, deleted exactly
    assert world.run(("live", IP2)) == ["sent", "done"] and "rev=3" in world.txt() and len(world.sent) == 3
    assert [op["confirmed"] for op in world.journal["done"]] == ["insync"] * 3 and world.journal["open"] is None


def test_the_first_change_publishes_this_owner_even_when_the_name_stays_parked(world):
    assert world.run(("parked", None)) == ["prepared", "marked", "sent", "done"]
    assert world.txt() == f'"v=1 rev=1 owner={OWNER} mode=parked target=none"' and len(world.sent) == 1


def test_the_wanted_state_already_there_sends_nothing(world):
    world.run(("live", IP))
    assert world.run(("live", IP)) == ["done"] and len(world.sent) == 1
    world.ns[2] = mover.pair(NAME, SETUP, None)        # one name server behind: not done, and still nothing sent
    assert world.run(("live", IP)) == ["pending", "pending"] and len(world.sent) == 1


def test_the_entry_is_in_the_journal_before_the_request_and_the_request_goes_once(world):
    world.run(("parked", None))
    seen = []
    real = world.send

    def send(batch):
        seen.append(copy.deepcopy(world.journal["open"]))
        return real(batch)
    world.send = send
    world.run(("live", IP))
    assert seen[0]["outcome"] == "dispatching" and seen[0]["batch"]["Comment"] == world.sent[-1]["Comment"] and seen[0]["want"]["rev"] == 2
    assert len(seen) == 1


@pytest.mark.parametrize("mode", ["lost-not-applied", "late"])
def test_an_unanswered_request_stays_open_on_the_old_state_and_blocks_every_change(world, mode):
    """The old pair, read from Route 53 and every name server, however often, proves nothing."""
    world.run(("parked", None))
    world.send_mode = mode
    assert world.run(("live", IP)) == ["unresolved"]
    for want in (("live", IP), ("parked", None), ("live", IP2), None):
        answer = mover.step(world, want)
        assert answer["state"] == "unresolved" and "the old state does not prove" in answer["text"]
    assert len(world.sent) == 2 and world.journal["open"]["outcome"] == "unanswered" and world.journal["open"]["id"] is None
    if mode == "late":                                 # then the request lands after all: closed by the wanted pair itself
        assert world.land() is True
        assert world.run(None) == ["settled"] and world.journal["done"][-1]["confirmed"] == "servers" and world.journal["rev"] == 2
        world.send_mode = "ok"
        assert world.run(("parked", None)) == ["sent", "done"] and "rev=3" in world.txt()


def test_a_request_applied_with_its_answer_lost_is_closed_only_by_every_name_server(world):
    world.run(("parked", None))
    world.send_mode, world.follow = "lost-applied", False
    assert world.run(("live", IP)) == ["unresolved"]   # the listing shows it; the name servers do not yet
    assert mover.step(world, None)["state"] == "unresolved"
    world.ns[:3] = [copy.deepcopy(world.sets)] * 3
    assert mover.step(world, None)["state"] == "unresolved"       # three of four
    world.ns[3] = None
    assert mover.step(world, None)["state"] == "unresolved"       # one gave no authoritative answer
    world.propagate()
    assert world.run(None) == ["settled"] and world.journal["done"][-1]["confirmed"] == "servers" and len(world.sent) == 2


def test_a_known_id_that_is_pending_is_not_outvoted_by_the_name_servers(world):
    world.status = "PENDING"
    assert world.run(("live", IP)) == ["prepared", "marked", "sent", "pending", "pending"]      # every server already gives it
    assert world.journal["open"]["id"] == "/change/C0001" and mover.step(world, ("parked", None))["state"] == "pending"
    world.status = None
    assert mover.step(world, None)["state"] == "pending" and "unreadable" in mover.step(world, None)["text"]
    world.status = "INSYNC"
    assert world.run(("live", IP)) == ["done"] and len(world.sent) == 1


def test_insync_with_a_name_server_behind_is_not_done(world):
    world.follow = False
    assert world.run(("live", IP)) == ["prepared", "marked", "sent", "pending", "pending"]
    world.propagate()
    assert world.run(None) == ["settled"] and world.run(("live", IP)) == ["done"]


def test_a_refusal_of_the_one_request_closes_it_and_changes_nothing(world):
    world.run(("parked", None))
    world.send_mode = "refused"
    before = copy.deepcopy(world.sets)
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "refused" and "InvalidChangeBatch" in answer["text"] and world.sets == before
    assert world.journal["open"] is None and world.journal["done"][-1]["outcome"] == "refused: InvalidChangeBatch"
    assert world.journal["rev"] == 1 and world.journal["published"]["rev"] == 1
    world.send_mode = "ok"
    assert world.run(("live", IP)) == ["sent", "done"] and "rev=2" in world.txt()      # the refused revision was never published


@pytest.mark.parametrize("how, state, sent", [("conflict", "conflict", 0), ("unknown-lost", "store-unknown", 0), ("unknown-kept", "never-sent", 0)])
def test_a_claim_that_was_not_written_for_sure_sends_nothing(world, how, state, sent):
    world.run(("parked", None))
    world.save_mode = [how]
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == state and len(world.sent) == 1 + sent
    if how == "unknown-kept":                          # found kept, and closed by the call that knows it did not send
        assert world.journal["open"] is None and world.journal["done"][-1]["outcome"] == "never_sent"
    assert world.run(("live", IP)) == ["sent", "done"]


def test_a_kept_claim_whose_closing_also_fails_stays_open_until_its_receipt_is_handed_in(world):
    world.run(("parked", None))
    world.save_mode = ["unknown-kept", "conflict"]
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "never-sent" and answer["receipt"]["outcome"] == "refused" and len(world.sent) == 1
    assert world.journal["open"]["outcome"] == "dispatching"       # a later call cannot know: it stays open
    assert mover.step(world, ("live", IP))["state"] == "unresolved" and len(world.sent) == 1
    assert mover.step(world, None, receipt=answer["receipt"])["state"] == "recorded" and world.journal["open"] is None
    assert world.journal["done"][-1]["outcome"] == "refused: never sent by its caller" and world.run(("live", IP)) == ["sent", "done"]


def test_a_caller_whose_claim_was_lost_never_closes_another_callers_accepted_change(world):
    """Two callers read one version. A's claim is not kept and its answer is lost; B claims,
    sends and is accepted before A looks again. A finds an open change with the same owner and number; it is not A's."""
    world.run(("parked", None))
    real_save, done = world.save, {}

    def save(version, journal):                        # A's claim write: not kept, not answered; then B's whole step
        if not done:
            done["b"] = True
            world.save = real_save
            assert mover.step(world, ("live", IP2))["state"] == "sent"
            return "unknown"
        return real_save(version, journal)
    world.save = save
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "store-unknown" and "nothing was sent" in answer["text"]
    assert world.journal["open"]["outcome"] == "accepted" and world.journal["open"]["id"] == "/change/C0002"   # B's, untouched
    assert world.journal["open"]["want"]["address"] == IP2 and len(world.sent) == 2


def test_done_is_only_said_for_the_state_asked_for_in_this_call(world):
    """An open change to live becomes confirmable while the caller now asks for parked."""
    world.run(("parked", None))
    world.status = "PENDING"
    assert world.run(("live", IP)) == ["sent", "pending", "pending"]
    world.status = "INSYNC"
    answer = mover.step(world, ("parked", None))
    assert answer["state"] == "settled" and "not the state asked for now" in answer["text"] and world.sets[0]["Type"] == "A"
    assert mover.step(world, None)["state"] == "idle"
    assert world.run(("parked", None)) == ["sent", "done"] and len(world.sets) == 1
    world.status = "PENDING"
    world.run(("live", IP))
    world.status = "INSYNC"
    assert mover.step(world, None)["state"] == "settled" and mover.step(world, ("live", IP))["state"] == "done"


def test_an_id_whose_write_was_not_answered_is_written_again_in_the_same_call(world):
    world.run(("parked", None))
    world.save_mode = ["ok", "unknown-lost"]           # the claim is kept; the id's first write is lost
    assert mover.step(world, ("live", IP))["state"] == "sent" and world.journal["open"]["id"] == "/change/C0002"
    w = World()
    w.run(("parked", None))
    w.save_mode = ["ok", "unknown-kept"]               # kept without an answer: found, not written twice
    saves = w.saves
    assert mover.step(w, ("live", IP))["state"] == "sent" and w.journal["open"]["id"] == "/change/C0002" and w.saves == saves + 2


@pytest.mark.parametrize("mode, outcome", [("ok", "accepted"), ("lost-applied", "unanswered"), ("refused", "refused")])
def test_a_receipt_that_cannot_be_written_is_handed_back_and_the_change_is_never_closed_without_it(world, mode, outcome):
    """Route 53 gave an id and the journal did not take it. The change is not settled by the name servers as if
    no id existed; it stays open until the receipt is handed in, and then its id decides."""
    world.run(("parked", None))
    world.send_mode, world.status = mode, "PENDING"
    world.save_mode = ["ok", "unknown-lost", "conflict"]
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "receipt-unsaved" and answer["receipt"]["outcome"] == outcome and world.journal["open"]["outcome"] == "dispatching"
    for want in (None, ("live", IP), ("parked", None)):      # every name server may already give the wanted pair
        again = mover.step(world, want)
        assert again["state"] == "unresolved" and "closed only with its receipt" in again["text"] and len(world.sent) == 2
    assert mover.step(world, None, receipt={"claim": "0" * 32, "outcome": "accepted", "detail": "/change/CX"})["state"] == "stopped"
    assert mover.step(world, None, receipt=answer["receipt"])["state"] == "recorded"
    if outcome == "accepted":
        assert world.journal["open"]["id"] == "/change/C0002" and mover.step(world, None)["state"] == "pending"    # its id decides
        world.status = "INSYNC"
        assert world.run(("live", IP)) == ["done"]
    elif outcome == "unanswered":
        assert world.run(("live", IP)) == ["done"] and world.journal["done"][-1]["confirmed"] == "servers"
    else:
        assert world.journal["open"] is None and world.journal["done"][-1]["outcome"] == "refused: InvalidChangeBatch"
    version, journal = world.version, copy.deepcopy(world.journal)                     # handed in again: the journal holds exactly it, and nothing is written
    assert mover.step(world, None, receipt=answer["receipt"])["state"] == "recorded" and (world.version, world.journal) == (version, journal)


def test_insync_with_the_name_changed_since_is_drift_and_stays_open(world):
    world.run(("parked", None))
    world.status = "PENDING"
    world.run(("live", IP))
    world.status = "INSYNC"
    world.sets = mover.pair(NAME, f'"v=1 rev=7 owner={"c" * 32} mode=parked target=none"', None)
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "drift" and "Nothing is repaired" in answer["text"] and world.journal["open"]["id"] and len(world.sent) == 2


def test_a_journal_of_another_zone_or_name_changes_nothing(world):
    world.run(("parked", None))
    world.journal["handover"]["name"] = "origin.other.example."
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "stopped" and "another zone or name" in answer["text"] and len(world.sent) == 1
    assert mover.step(world, None, receipt={"claim": "0" * 32, "outcome": "accepted", "detail": "x"})["state"] == "stopped"


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.sets.clear(), "an absent or other name is never taken over"),
    (lambda w: w.sets.append({"Name": NAME, "Type": "A", "TTL": 60, "ResourceRecords": [{"Value": IP}]}), "an absent or other name is never taken over"),
    (lambda w: w.sets[0].update(TTL=300), "an absent or other name is never taken over"),
    (lambda w: w.sets[0]["ResourceRecords"][0].update(Value=f'"v=1 rev=4 owner={"a" * 32} mode=parked target=none"'), "an absent or other name is never taken over"),
    (lambda w: setattr(w, "mark", "f" * 32), "the hand-over mark exists and the journal records no hand-over"),
])
def test_the_hand_over_refuses_a_name_that_is_not_the_setup_record_alone_and_a_mark_without_a_journal(world, bend, why):
    bend(world)
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "stopped" and why in answer["text"] and world.sent == [] and world.journal is None


def test_a_crash_on_either_side_of_the_mark_is_resumed(world):
    assert mover.step(world, ("live", IP))["state"] == "prepared" and world.mark is None       # crash before the mark
    assert world.run(("live", IP)) == ["marked", "sent", "done"]
    w = World()
    mover.step(w, ("live", IP))
    w.mark_mode = "unknown-made"                       # the mark was made, its answer lost
    assert mover.step(w, ("live", IP))["state"] == "retry" and w.sent == []
    assert w.run(("live", IP)) == ["sent", "done"]
    w = World()
    mover.step(w, ("live", IP))
    w.mark_mode = "unknown-not-made"
    assert mover.step(w, ("live", IP))["state"] == "retry"
    w.mark_mode = "ok"
    assert w.run(("live", IP)) == ["marked", "sent", "done"]


def test_a_mark_that_names_another_hand_over_stops_everything(world):
    mover.step(world, ("live", IP))
    world.mark = "e" * 32
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "stopped" and "somebody else took the name over" in answer["text"] and world.sent == []


def test_the_setup_value_changed_between_the_hand_over_and_the_first_change_stops_it(world):
    mover.step(world, ("live", IP))
    mover.step(world, ("live", IP))
    world.sets = mover.pair(NAME, '"v=1 rev=0 owner=setup-ffffffffffffffff mode=parked target=none"', None)
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "stopped" and "no longer holds the setup value" in answer["text"] and world.sent == []


@pytest.mark.parametrize("bend", [
    lambda w: w.sets.__setitem__(0, dict(w.sets[0], ResourceRecords=[{"Value": IP2}])),                  # the address changed by hand
    lambda w: w.sets.pop(0),                                                                            # the address removed
    lambda w: w.sets.append({"Name": NAME, "Type": "AAAA", "TTL": 60, "ResourceRecords": [{"Value": "::1"}]}),
    lambda w: w.sets[1]["ResourceRecords"][0].update(Value=f'"v=1 rev=9 owner={"b" * 32} mode=live target={IP}"'),
])
def test_a_name_that_is_not_as_this_mover_left_it_is_not_changed(world, bend):
    world.run(("live", IP))
    bend(world)
    answer = mover.step(world, ("parked", None))
    assert answer["state"] == "stopped" and len(world.sent) == 1


@pytest.mark.parametrize("want", [("live", None), ("parked", IP), ("live", "999.1.1.1"), ("live", "18.117.5"), ("asleep", None)])
def test_a_want_that_is_no_state_of_the_plan_changes_nothing(world, want):
    world.run(("parked", None))
    assert mover.step(world, want)["state"] == "stopped" and len(world.sent) == 1


def test_a_revision_is_never_used_twice_and_closed_history_is_cut_while_ownership_stays(world):
    world.run(("parked", None))
    for n in range(8):
        assert world.run(("live", IP) if n % 2 == 0 else ("parked", None))[-1] == "done"
    revs = [int(mover.FORM.fullmatch(c["ResourceRecordSet"]["ResourceRecords"][0]["Value"]).group(1))
            for b in world.sent for c in b["Changes"] if c["Action"] == "CREATE" and c["ResourceRecordSet"]["Type"] == "TXT"]
    assert revs == list(range(1, 10)) and len(world.journal["done"]) == mover.KEEP
    assert world.journal["handover"]["id"] == OWNER and world.journal["seq"] == 9 and world.journal["rev"] == 9


def test_what_cannot_be_read_stops_the_call_and_sends_nothing(world):
    world.run(("parked", None))

    def broken():
        raise mover.Unreadable("the listing did not read whole")
    world.listing = broken
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "stopped" and "did not read whole" in answer["text"] and len(world.sent) == 1


def test_view_writes_nothing_also_when_it_sees_what_a_step_would_close(world):
    world.run(("parked", None))
    world.send_mode = "lost-applied"
    mover.step(world, ("live", IP))                    # open, unanswered, and already given everywhere: a step would close it
    before, saves, sent = (world.version, copy.deepcopy(world.journal), world.mark), world.saves, len(world.sent)
    lines = "\n".join(mover.view(world))
    assert (world.version, world.journal, world.mark) == before and world.saves == saves and len(world.sent) == sent
    assert "OPEN change 2" in lines and "UNRESOLVED" in lines and f"hand-over mark: {OWNER}" in lines and "name server 4" in lines
    empty = World()
    lines = "\n".join(mover.view(empty))
    assert "empty (no hand-over yet)" in lines and "hand-over mark: not there" in lines and empty.saves == 0


def failing(world, name, calls):
    """Make world.<name> raise Unreadable on the calls numbered in `calls` (counted from 1, from now on)."""
    real, count = getattr(world, name), {"n": 0}

    def wrapped(*args):
        count["n"] += 1
        if count["n"] in calls:
            raise mover.Unreadable(f"the journal is unavailable ({name} {count['n']})")
        return real(*args)
    setattr(world, name, wrapped)


@pytest.mark.parametrize("break_it", [
    lambda w: failing(w, "save", {2}) or failing(w, "load", {2}),            # the receipt's save raises, then the reading
    lambda w: failing(w, "save", {2, 3}),                                    # the receipt's save raises, and its second save
    lambda w: failing(w, "save", {2}),                                       # the receipt's save raises once: written at the second try
    lambda w: (w.save_mode.extend(["ok", "unknown-lost"]), failing(w, "load", {2})),   # an unanswered save, then the reading raises
])
def test_a_store_that_raises_after_the_request_never_costs_the_caller_its_receipt(world, break_it):
    """Route 53 gave an id; the store raises. The id comes back to the caller."""
    world.run(("parked", None))
    break_it(world)
    answer = mover.step(world, ("live", IP))
    if answer["state"] == "sent":                      # one raise only: the same call wrote it at its second try
        assert world.journal["open"]["id"] == "/change/C0002"
    else:
        assert answer["state"] == "receipt-unsaved" and answer["receipt"] == {"claim": world.journal["open"]["claim"], "outcome": "accepted", "detail": "/change/C0002"}
        assert world.journal["open"]["outcome"] == "dispatching" and len(world.sent) == 2
        assert mover.step(world, None, receipt=answer["receipt"])["state"] == "recorded" and world.journal["open"]["id"] == "/change/C0002"
    assert world.run(("live", IP)) == ["done"] and len(world.sent) == 2


def test_a_store_that_raises_while_the_receipt_is_handed_in_hands_it_back_again(world):
    world.run(("parked", None))
    world.save_mode = ["ok", "unknown-lost", "conflict"]
    receipt = mover.step(world, ("live", IP))["receipt"]
    failing(world, "save", {1, 2})
    again = mover.step(world, None, receipt=receipt)
    assert again["state"] == "receipt-unsaved" and again["receipt"] == receipt and world.journal["open"]["outcome"] == "dispatching"
    failing(world, "load", {1})                        # and when the journal cannot even be read at the hand-in
    again = mover.step(world, None, receipt=receipt)
    assert again["state"] == "receipt-unsaved" and again["receipt"] == receipt
    assert mover.step(world, None, receipt=receipt)["state"] == "recorded"


@pytest.mark.parametrize("break_it, kept", [
    (lambda w: (w.save_mode.append("unknown-kept"), failing(w, "save", {2})), True),     # the claim is kept; its closing raises
    (lambda w: (w.save_mode.append("unknown-kept"), failing(w, "load", {2})), True),     # the claim is kept; the reading raises
    (lambda w: failing(w, "save", {1}) or failing(w, "load", {2}), False),               # the claim's own save raises, then the reading
])
def test_a_store_that_raises_around_a_claim_never_costs_the_caller_its_knowledge_that_it_did_not_send(world, break_it, kept):
    world.run(("parked", None))
    break_it(world)
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "never-sent" and answer["receipt"]["outcome"] == "refused" and len(world.sent) == 1
    handed = mover.step(world, None, receipt=answer["receipt"])
    if kept:
        assert handed["state"] == "recorded" and world.journal["open"] is None and world.journal["done"][-1]["outcome"] == "refused: never sent by its caller"
    else:
        assert handed["state"] == "void" and world.journal["open"] is None          # the claim was never kept, and behind the fence it cannot be: settled without a change
    assert world.run(("live", IP)) == ["sent", "done"]


def test_an_adapter_that_cannot_say_whether_the_request_went_out_is_recorded_as_unanswered(world):
    world.run(("parked", None))
    failing(world, "send", {1})
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "unresolved" and world.journal["open"]["outcome"] == "unanswered" and world.sent == world.sent[:1]
    assert mover.step(world, ("live", IP))["state"] == "unresolved"


def test_a_receipt_is_never_written_into_another_claims_open_change(world):
    """The receipt's write is not answered, and when the journal is read again its open change is another claim's
    (this one's was closed meanwhile and a new one claimed). The receipt is handed back; the other change is untouched."""
    world.run(("parked", None))
    real_save, state = world.save, {"n": 0}

    def save(version, journal):
        state["n"] += 1
        if state["n"] == 2:                            # the receipt's write: lost, and the journal moves on under it
            other = dict(journal["open"], claim="d" * 32, outcome="dispatching", id=None)
            world.journal, world.version = dict(world.journal, open=other), world.version + 1
            return "unknown"
        return real_save(version, journal)
    world.save = save
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "receipt-unsaved" and answer["receipt"]["detail"] == "/change/C0002"
    assert world.journal["open"]["claim"] == "d" * 32 and world.journal["open"]["outcome"] == "dispatching" and world.journal["open"]["id"] is None


def test_a_request_the_adapter_did_not_launch_closes_its_claim_as_never_sent(world):
    world.run(("parked", None))
    world.send = lambda batch: ("unsent", "the run's time was over")
    answer = mover.step(world, ("live", IP))
    assert answer["state"] == "never-sent" and "was not launched" in answer["text"] and world.journal["open"] is None
    assert world.journal["done"][-1]["outcome"] == "refused: never sent by its caller: the run's time was over" and world.journal["rev"] == 1


def deaf(world):
    """A world whose name servers cannot be asked: the lifecycle function's."""
    def never():
        raise AssertionError("the name servers were asked under the insync rule")
    world.servers = never
    return world


def test_the_insync_rule_confirms_a_change_by_its_id_and_the_listing_and_asks_no_name_server():
    """the step 6 owner design, section 6: the owner's proof rule."""
    w = deaf(World())
    states = []
    for _ in range(8):
        states.append(mover.step(w, ("live", IP), proof="insync")["state"])
        if states[-1] == "done":
            break
    assert states == ["prepared", "marked", "sent", "done"]
    published = w.journal["published"]
    assert published["id"] == "/change/C0001" and published["confirmed"] == "insync" and published["address"] == IP
    assert mover.step(w, ("live", IP), proof="insync")["state"] == "done" and len(w.sent) == 1      # recognised by its id, nothing sent
    w.status = "PENDING"
    again = mover.step(w, ("live", IP), proof="insync")
    assert again["state"] == "pending" and "reads PENDING, not INSYNC" in again["text"] and len(w.sent) == 1


def test_under_the_insync_rule_a_change_is_not_done_before_its_id_reads_insync_or_when_the_listing_moved():
    w = deaf(World())
    w.status = "PENDING"
    for _ in range(3):
        mover.step(w, ("live", IP), proof="insync")
    assert mover.step(w, ("live", IP), proof="insync")["state"] == "pending" and w.journal["open"] is not None
    w.status = "INSYNC"
    w.sets = mover.pair(NAME, w.sets[1]["ResourceRecords"][0]["Value"].replace(IP, IP2), IP2)      # somebody changed the name since
    assert mover.step(w, ("live", IP), proof="insync")["state"] == "drift" and w.journal["open"] is not None


@pytest.mark.parametrize("mode", ["lost-applied", "lost-not-applied"])
def test_under_the_insync_rule_a_change_without_an_id_is_never_settled_by_the_listing(mode):
    w = deaf(World())
    w.send_mode = mode
    for _ in range(3):
        last = mover.step(w, ("live", IP), proof="insync")
    assert last["state"] == "unresolved" and w.journal["open"]["outcome"] == "unanswered"
    for _ in range(3):
        again = mover.step(w, ("live", IP), proof="insync")
        assert again["state"] == "unresolved" and "can confirm only a change by its id" in again["text"] and len(w.sent) == 1
    servers = World.servers.__get__(w)                  # a caller that DOES read the name servers settles it, when it applied
    w.servers = servers
    settled = mover.step(w, ("live", IP))
    assert settled["state"] == ("done" if mode == "lost-applied" else "unresolved") and len(w.sent) == 1


def unanswered(mode="lost-applied"):
    """A change under the insync rule whose one request was sent and not answered: recorded as that, without an id."""
    w = deaf(World())
    w.send_mode = mode
    for _ in range(3):
        last = mover.step(w, ("live", IP), proof="insync")
    assert last["state"] == "unresolved" and (w.journal["open"]["outcome"], w.journal["open"]["id"]) == ("unanswered", None) and len(w.sent) == 1
    return w


def test_a_change_recorded_as_unanswered_takes_its_own_requests_later_acceptance_and_is_then_confirmed_by_its_id():
    """The owner's contract, I3 in v .10 (trace 31): the request's own answer comes late."""
    w = unanswered()
    claim = w.journal["open"]["claim"]
    receipt = {"claim": claim, "outcome": "accepted", "detail": "/change/C0001"}
    assert mover.step(w, None, receipt=dict(receipt, claim="f" * 32), proof="insync")["state"] == "stopped" and w.journal["open"]["outcome"] == "unanswered"
    got = mover.step(w, None, receipt=receipt, proof="insync")
    assert got["state"] == "recorded" and (w.journal["open"]["outcome"], w.journal["open"]["id"]) == ("accepted", "/change/C0001")
    version, journal = w.version, copy.deepcopy(w.journal)
    assert mover.step(w, None, receipt=receipt, proof="insync")["state"] == "recorded" and (w.version, w.journal) == (version, journal)      # the same receipt again: it is there
    for other in (dict(receipt, detail="/change/C9999"), dict(receipt, outcome="refused", detail="InvalidChangeBatch"), dict(receipt, outcome="unanswered", detail="late")):
        got = mover.step(w, None, receipt=other, proof="insync")                              # accepted takes nothing more, and the answer says what is there
        assert got["state"] == "stopped" and got["journal"] == {"where": "open", "outcome": "accepted", "id": "/change/C0001"} and (w.version, w.journal) == (version, journal)
    done = mover.step(w, ("live", IP), proof="insync")
    assert done["state"] == "done" and (done["evidence"]["id"], done["evidence"]["claim"], done["evidence"]["confirmed"]) == ("/change/C0001", claim, "insync") and len(w.sent) == 1


def test_a_change_recorded_as_unanswered_takes_route_53s_later_refusal_and_is_closed_with_nothing_published():
    w = unanswered("lost-not-applied")
    published, claim = copy.deepcopy(w.journal["published"]), w.journal["open"]["claim"]
    got = mover.step(w, None, receipt={"claim": claim, "outcome": "refused", "detail": "InvalidChangeBatch"}, proof="insync")
    assert got["state"] == "recorded" and w.journal["open"] is None and w.journal["published"] == published
    assert (w.journal["done"][-1]["claim"], w.journal["done"][-1]["outcome"], w.journal["done"][-1]["confirmed"]) == (claim, "refused: InvalidChangeBatch", None)
    w.send_mode = "ok"                                   # nothing is open any more: the change can be asked anew, as a new claim
    states = [mover.step(w, ("live", IP), proof="insync")["state"] for _ in range(2)]
    assert states == ["sent", "done"] and len(w.sent) == 2 and w.journal["published"]["claim"] != claim


@pytest.mark.parametrize("says", [{"outcome": "unanswered", "detail": "TimeoutExpired"}, {"outcome": "refused", "detail": "never sent by its caller"},
                                  {"outcome": "refused", "detail": "never sent by its caller: the budget was over"}])
def test_a_receipt_that_says_less_settles_nothing_of_a_change_recorded_as_unanswered(says):
    """"Not answered" again is nothing new, and "never sent" is no answer of a request that is recorded as sent."""
    assert mover.NEVER_SENT == "never sent by its caller"
    w = unanswered()
    version, journal = w.version, copy.deepcopy(w.journal)
    got = mover.step(w, None, receipt=dict(says, claim=journal["open"]["claim"]), proof="insync")
    assert got["state"] == ("recorded" if says["outcome"] == "unanswered" else "stopped") and (w.version, w.journal) == (version, journal)      # "not answered" is what the journal holds
    assert got["state"] == "recorded" or got["journal"] == {"where": "open", "outcome": "unanswered", "id": None}


@pytest.mark.parametrize("saves, said, outcome", [(["unknown-lost"], "recorded", "accepted"), (["unknown-kept"], "recorded", "accepted"), (["conflict"], "recorded", "accepted"),
                                                  (["unknown-lost", "unknown-lost"], "receipt-unsaved", "unanswered")])
def test_a_late_receipt_whose_write_is_not_answered_is_read_back_and_written_again(saves, said, outcome):
    """The read-back does not take an unanswered entry of the same claim for the receipt: it writes it once more."""
    w = unanswered()
    receipt = {"claim": w.journal["open"]["claim"], "outcome": "accepted", "detail": "/change/C0001"}
    w.save_mode = list(saves)
    got = mover.step(w, None, receipt=receipt, proof="insync")
    assert got["state"] == said and w.journal["open"]["outcome"] == outcome and (got.get("receipt") == receipt) == (said == "receipt-unsaved")
    assert mover.step(w, None, receipt=receipt, proof="insync")["state"] == "recorded" and w.journal["open"]["id"] == "/change/C0001"


def moved_at_the_read_back(w, change):
    """Make the world's SECOND read of a call show a journal that `change` altered meanwhile; the reads made, to be counted."""
    real, reads = w.load, []

    def load():
        reads.append(1)
        if len(reads) == 2:
            w.journal, w.version = change(copy.deepcopy(w.journal)), w.version + 1
        return real()
    w.load = load
    return reads


MEANWHILE = {"accepted with another id": lambda j: dict(j, open=dict(j["open"], outcome="accepted", id="/change/C9999")),
             "closed by another refusal": lambda j: mover.close(j, j["open"], "refused: AccessDenied", None, "meanwhile")}


@pytest.mark.parametrize("meanwhile", sorted(MEANWHILE))
@pytest.mark.parametrize("incoming", [{"outcome": "accepted", "detail": "/change/C0001"}, {"outcome": "refused", "detail": "InvalidChangeBatch"}])
def test_a_receipt_is_not_called_recorded_when_the_journal_read_back_holds_another_answer(incoming, meanwhile):
    """The owner's contract, trace 35, the name's side: the receipt's write is not answered,
    and the journal read back holds ANOTHER answer for that claim: an acceptance with another id, or a closing this
    receipt did not make. That is not this receipt: stopped, as at the hand-in's entry, nothing written, and an
    accepted id stays as it is."""
    w = unanswered()
    receipt = dict(incoming, claim=w.journal["open"]["claim"])
    reads, saves = moved_at_the_read_back(w, MEANWHILE[meanwhile]), w.saves
    w.save_mode = ["unknown-lost"]
    got = mover.step(w, None, receipt=receipt, proof="insync")
    version, journal = w.version, copy.deepcopy(w.journal)
    assert got["state"] == "stopped" and "receipt" not in got and "nothing was written" in got["text"] and len(reads) == 2 and w.saves == saves + 1
    assert got["journal"] == mover.where(journal, receipt["claim"]) and got["journal"]["where"] == ("open" if meanwhile == "accepted with another id" else "closed")
    if meanwhile == "accepted with another id":
        assert (journal["open"]["outcome"], journal["open"]["id"]) == ("accepted", "/change/C9999")
    else:
        assert journal["open"] is None and journal["done"][-1]["outcome"] == "refused: AccessDenied"
    assert not mover.holds(journal, receipt)
    assert mover.step(w, None, receipt=receipt, proof="insync")["state"] == "stopped" and (w.version, w.journal) == (version, journal) and len(w.sent) == 1


def test_a_refusal_whose_write_was_kept_without_an_answer_is_found_closed_by_the_entry_it_made():
    """The control: the write applied and only its answer was lost. The journal read back holds exactly this receipt."""
    w = unanswered("lost-not-applied")
    receipt = {"claim": w.journal["open"]["claim"], "outcome": "refused", "detail": "InvalidChangeBatch"}
    w.save_mode = ["unknown-kept"]
    assert mover.step(w, None, receipt=receipt, proof="insync")["state"] == "recorded" and w.journal["open"] is None
    assert (w.journal["done"][-1]["claim"], w.journal["done"][-1]["outcome"]) == (receipt["claim"], "refused: InvalidChangeBatch") and mover.holds(w.journal, receipt)


def test_the_journal_holds_a_receipt_only_as_exactly_that_answer():
    """holds(): the claim open with that very outcome, and for an acceptance that id; or closed by the entry that
    answer makes. "Closed" alone, or "cannot take it", is not the receipt."""
    w = unanswered()
    j, claim = w.journal, w.journal["open"]["claim"]
    accepted, refused = {"claim": claim, "outcome": "accepted", "detail": "/change/C0001"}, {"claim": claim, "outcome": "refused", "detail": "InvalidChangeBatch"}
    unheard = {"claim": claim, "outcome": "unanswered", "detail": "TimeoutExpired"}
    assert mover.holds(j, unheard) and not mover.holds(j, accepted) and not mover.holds(j, refused)        # open, recorded as unanswered
    assert not mover.holds(dict(j, open=dict(j["open"], claim="e" * 32)), unheard)                         # another claim's open change, with the same outcome
    taken = dict(j, open=dict(j["open"], outcome="accepted", id="/change/C0001"))
    assert mover.holds(taken, accepted) and not mover.holds(taken, dict(accepted, detail="/change/C9999")) and not mover.holds(taken, refused) and not mover.holds(taken, unheard)
    confirmed = mover.close(taken, taken["open"], "accepted", "insync", "later")                            # closed as confirmed, with that id
    assert mover.holds(confirmed, accepted) and not mover.holds(confirmed, dict(accepted, detail="/change/C9999")) and not mover.holds(confirmed, refused)
    closed = mover.close(j, j["open"], "refused: InvalidChangeBatch", None, "later")
    assert mover.holds(closed, refused) and not mover.holds(closed, dict(refused, detail="AccessDenied")) and not mover.holds(closed, accepted) and not mover.holds(closed, unheard)
    assert not mover.holds(closed, dict(refused, claim="f" * 32)) and not mover.holds(None, refused) and not mover.holds({}, accepted)


def test_the_call_that_sent_a_change_hands_its_receipt_back_when_the_journal_read_back_holds_another_answer():
    """Trace 35 in the mover's own send path: what Route 53 answered goes to the caller, and is not called written,
    when the journal read back shows another answer for that claim; handed in, it is stopped, and the id there stays."""
    w = deaf(World())
    for _ in range(2):
        mover.step(w, ("live", IP), proof="insync")      # the hand-over's two steps
    reads = moved_at_the_read_back(w, MEANWHILE["accepted with another id"])
    w.save_mode = ["ok", "unknown-lost"]                 # the claim is kept; the receipt's write is not answered
    got = mover.step(w, ("live", IP), proof="insync")
    claim = w.journal["open"]["claim"]
    assert got["state"] == "receipt-unsaved" and got["receipt"] == {"claim": claim, "outcome": "accepted", "detail": "/change/C0001"} and len(reads) == 2 and len(w.sent) == 1
    assert w.journal["open"]["id"] == "/change/C9999"
    assert mover.step(w, None, receipt=got["receipt"], proof="insync")["state"] == "stopped" and w.journal["open"]["id"] == "/change/C9999"


def test_a_published_state_without_a_recorded_id_is_not_recognised_under_the_insync_rule():
    """A state published before this rule existed, or confirmed by the name servers alone, carries no id."""
    w = World()
    w.send_mode = "lost-applied"
    for _ in range(4):
        mover.step(w, ("live", IP))                      # confirmed by the servers, with no id
    assert w.journal["published"]["confirmed"] == "servers" and w.journal["published"]["id"] is None
    stopped = mover.step(deaf(w), ("live", IP), proof="insync")
    assert stopped["state"] == "stopped" and "has no change id recorded with it" in stopped["text"] and len(w.sent) == 1
    w.send_mode = "ok"
    states = [mover.step(w, ("parked", None), proof="insync")["state"] for _ in range(2)]       # its next change records one
    assert states == ["sent", "done"] and w.journal["published"]["id"] == "/change/C0002"


def test_the_default_rule_is_unchanged_and_an_unknown_rule_does_nothing():
    w = World()
    w.follow = False                                    # the name servers do not follow yet
    for _ in range(3):
        mover.step(w, ("live", IP))
    assert mover.step(w, ("live", IP))["state"] == "pending"       # INSYNC and listed, and still not done: the servers decide
    assert mover.step(w, ("live", IP), proof="listing") == {"state": "stopped", "text": "not a proof rule: 'listing'"}
    w.propagate()
    assert mover.step(w, ("live", IP))["state"] == "done" and w.journal["published"]["confirmed"] == "insync"


def test_a_done_says_what_it_rests_on_at_the_journal_version_it_was_produced():
    """The owner's contract, I1, and the adapter's, section 12 (change 2): a done carries its evidence, the target, the
    revision, the claim and change id that published it, how THIS result was confirmed and the journal version at which
    that holds; and the published state keeps its claim, since the capped history is no source for it."""
    w = deaf(World())
    got = {}
    for _ in range(8):
        got = mover.step(w, ("live", IP), proof="insync")
        if got["state"] == "done":
            break
    published, version = w.journal["published"], w.version
    assert got["evidence"] == {"target": ["live", IP], "revision": published["rev"], "claim": published["claim"], "id": "/change/C0001",
                               "confirmed": "insync", "version": version}                    # the version AFTER the closing was written
    assert published["claim"] == w.journal["done"][-1]["claim"] and mover.ID.fullmatch(published["claim"])
    again = mover.step(w, ("live", IP), proof="insync")                                       # already published: nothing written, the version read
    assert again["state"] == "done" and again["evidence"] == got["evidence"] and w.version == version and len(w.sent) == 1
    for state in ("sent", "pending", "settled", "idle"):                                      # only a done carries it
        assert "evidence" not in mover.result(state, "")
    parked = [mover.step(w, ("parked", None), proof="insync") for _ in range(3)][-1]
    assert parked["state"] == "done" and parked["evidence"]["target"] == ["parked", None] and parked["evidence"]["version"] == w.version
    assert parked["evidence"]["claim"] != got["evidence"]["claim"] and parked["evidence"]["revision"] == got["evidence"]["revision"] + 1


def test_under_the_insync_rule_a_published_state_without_its_claim_is_not_recognised():
    """A state published before the mover kept the claim with it has an id and no claim: the insync rule does not say done
    for it, and sends nothing; the operator's rule still recognises it, with what evidence there is."""
    w = World()
    assert w.run(("live", IP))[-1] == "done"
    w.journal["published"].pop("claim")
    deaf_w = deaf(copy.deepcopy(w))
    got = mover.step(deaf_w, ("live", IP), proof="insync")
    assert got["state"] == "stopped" and "has no claim recorded with it" in got["text"] and len(deaf_w.sent) == len(w.sent)
    plain = mover.step(w, ("live", IP))
    assert plain["state"] == "done" and plain["evidence"]["claim"] is None and plain["evidence"]["confirmed"] == "servers"


class HeldClaim:
    """The world's store with ONE write on its way: the first write that claims a new change is not answered and not
    applied. arrive() delivers it: like every conditional write it applies only while the journal is at its version."""

    def __init__(self, w):
        self.real, self.write = w.save, None
        w.save = self.save

    def save(self, version, journal):
        if self.write is None and (journal.get("open") or {}).get("outcome") == "dispatching":
            self.write = (version, copy.deepcopy(journal))
            return "unknown"
        return self.real(version, journal)

    def arrive(self):
        return self.real(*self.write)


def claiming(saves=()):
    """(the world, its held claim, what the step answered, the journal before): a change to live whose claim's own write
    is not answered and stays on its way; `saves` are the answers of the writes the step makes after it."""
    w = World()
    w.run(("parked", None))
    before, held = (w.version, copy.deepcopy(w.journal), len(w.sent)), HeldClaim(w)
    w.save_mode = list(saves)
    got = mover.step(w, ("live", IP))
    assert held.write is not None and held.write[0] == before[0] and len(w.sent) == before[2]      # nothing went to Route 53
    return w, held, got, before


def test_a_claim_that_reads_back_absent_is_fenced_before_the_call_says_that_nothing_is_owed():
    """The owner's contract v .12, I3 and trace 36: the claim's own
    write is not answered and the journal reads back without it. That is no evidence: the journal as read is written
    again, unchanged; then nothing is owed, and the claim's write, delivered late, is refused by its condition."""
    w, held, got, (version, journal, sent) = claiming()
    assert got["state"] == "store-unknown" and "can no longer be written" in got["text"] and "receipt" not in got
    assert (w.version, w.journal) == (version + 1, journal) and len(w.sent) == sent      # the fence: the same journal, one version further
    assert held.arrive() == "conflict" and w.journal == journal
    assert w.run(("live", IP)) == ["sent", "done"]


@pytest.mark.parametrize("fence", ["unknown-lost", "conflict", "unknown-kept"])
@pytest.mark.parametrize("lands", [False, True])
def test_a_fence_that_is_not_confirmed_hands_the_never_sent_receipt_back_and_void_is_said_only_behind_one(fence, lands):
    """Trace 36 and 37: with the fence not confirmed the call hands back the receipt that says nothing was sent. Handed
    in while the claim is still not there, the journal is fenced again and the receipt is void: settled without a
    change. A claim that landed meanwhile is closed by the receipt as never sent."""
    w, held, got, (version, journal, sent) = claiming([fence])
    receipt = got["receipt"]
    assert got["state"] == "never-sent" and (receipt["outcome"], receipt["detail"]) == ("refused", mover.NEVER_SENT) and w.journal == journal
    if lands and fence != "unknown-kept":
        assert held.arrive() == "ok" and w.journal["open"]["outcome"] == "dispatching"
        handed = mover.step(w, None, receipt=receipt)
        assert handed["state"] == "recorded" and w.journal["open"] is None and w.journal["done"][-1]["outcome"] == "refused: never sent by its caller"
    else:
        handed = mover.step(w, None, receipt=receipt)
        assert handed["state"] == "void" and handed["journal"]["where"] == "absent" and w.journal == journal and held.arrive() == "conflict"
    assert len(w.sent) == sent and w.run(("live", IP)) == ["sent", "done"]


def test_a_fence_that_loses_to_the_claim_stops_and_the_receipt_then_closes_the_claim():
    """Trace 37, the order claim before fence: the hand-in reads the journal without the claim, and the claim's write
    lands before the fence. The fence loses its condition: stopped, not void; the next hand-in finds the claim."""
    w, held, got, (version, journal, sent) = claiming(["unknown-lost"])
    receipt, real = got["receipt"], w.load

    def read_and_then_it_lands():
        read = real()
        w.load = real
        assert held.arrive() == "ok"
        return read
    w.load = read_and_then_it_lands
    judged = mover.step(w, None, receipt=receipt)
    assert judged["state"] == "stopped" and "not settled" in judged["text"] and judged["journal"]["where"] == "absent" and w.journal["open"]["outcome"] == "dispatching"
    assert mover.step(w, None, receipt=receipt)["state"] == "recorded" and w.journal["open"] is None and len(w.sent) == sent


def test_a_never_sent_closing_whose_answer_was_lost_is_the_receipts_record_and_other_receipts_get_no_fence():
    """Trace 37: the claim was kept, its closing as never sent was kept too, and both answers
    were lost. The receipt handed in is recorded by that closing, with no fence and no write. A receipt of a request
    that WAS sent, whose claim is not there, is stopped, and nothing is written for it either."""
    w = World()
    w.run(("parked", None))
    sent = len(w.sent)
    w.save_mode = ["unknown-kept", "unknown-kept"]
    got = mover.step(w, ("live", IP))
    assert got["state"] == "never-sent" and w.journal["open"] is None and w.journal["done"][-1]["outcome"] == "never_sent"
    version, journal = w.version, copy.deepcopy(w.journal)
    assert mover.step(w, None, receipt=got["receipt"])["state"] == "recorded" and (w.version, w.journal) == (version, journal)
    stray = mover.step(w, None, receipt={"claim": "f" * 32, "outcome": "accepted", "detail": "/change/C0007"})
    assert stray["state"] == "stopped" and stray["journal"] == {"where": "absent", "outcome": None, "id": None} and (w.version, w.journal) == (version, journal)
    refusal = mover.step(w, None, receipt={"claim": got["receipt"]["claim"], "outcome": "refused", "detail": "InvalidChangeBatch"})      # Route 53's refusal is not that closing
    assert refusal["state"] == "stopped" and refusal["journal"]["outcome"] == "never_sent" and len(w.sent) == sent


def test_only_a_never_sent_receipt_of_a_journal_of_this_mover_is_fenced_and_only_a_confirmed_fence_is_void():
    """The owner's contract v .12, I3: the fence is a confirmed write of a valid journal just read, for a receipt that
    says never sent. A receipt that only carries those words, a fence that is not answered, and a mover with no
    journal at all: stopped, with nothing written."""
    w, held, got, (version, journal, sent) = claiming(["unknown-lost"])
    receipt = got["receipt"]
    odd = mover.step(w, None, receipt=dict(receipt, outcome="unanswered"))      # "not answered" is no never-sent receipt, whatever its detail says
    assert odd["state"] == "stopped" and (w.version, w.journal) == (version, journal)
    w.save_mode = ["unknown-lost"]
    unsure = mover.step(w, None, receipt=receipt)                                 # the fence was not answered: nothing is final
    assert unsure["state"] == "stopped" and "not settled" in unsure["text"] and (w.version, w.journal) == (version, journal)
    assert mover.step(w, None, receipt=receipt)["state"] == "void" and w.journal == journal
    fresh = World()                                                               # no journal: nothing is made for a fence
    assert mover.step(fresh, None, receipt=receipt)["state"] == "stopped" and fresh.saves == 0 and fresh.journal is None


# --- what a fence and every fact about a claim rest on: this mover's whole journal (the owner's contract v .13, I3, trace 40;
# --- more cases ---
NINE = "9" * 32
ENTRY = {"seq": 9, "claim": "c" * 32, "outcome": "unanswered", "id": None}      # a change, as far as the check reads one


def bent(j, path, value="gone"):
    """A copy of the journal with the member at `path` taken out, or replaced."""
    j = copy.deepcopy(j)
    at = j
    for key in path[:-1]:
        at = at[key]
    if value == "gone":
        del at[path[-1]]
    else:
        at[path[-1]] = value
    return j


def publishing(j, **change):
    """The journal with its published state changed and the text that goes with the change: only the members differ."""
    state = dict(j["published"], **change)
    return dict(j, published=dict(state, txt=mover.txt(state["rev"], j["owner"], state["mode"], state["address"])))


def another_hand_over(j):
    """The same zone and name taken over by somebody else: another identity with its own owner, whole in itself."""
    published = j["published"] and dict(j["published"], txt=mover.txt(j["published"]["rev"], NINE, j["published"]["mode"], j["published"]["address"]))
    return dict(j, owner=NINE, handover=dict(j["handover"], id=NINE), published=published)


NOT_WHOLE = {
    "only a hand-over": lambda j: {"handover": {"zone": ZONE, "name": NAME}},
    "no mapping": lambda j: [j],
    "a hand-over that is no mapping": lambda j: bent(j, ("handover",), "mine"),
    "a hand-over for another zone": lambda j: bent(j, ("handover", "zone"), "ZOTHER"),
    "a hand-over for another name": lambda j: bent(j, ("handover", "name"), "origin.other.example."),
    "no identity of the hand-over": lambda j: bent(j, ("handover", "id")),
    "an identity of the hand-over that is none": lambda j: bent(j, ("handover", "id"), "mine"),
    "no setup value": lambda j: bent(j, ("handover", "setup")),
    "a setup value that is none": lambda j: bent(j, ("handover", "setup"), j["published"]["txt"]),
    "no time of the hand-over": lambda j: bent(j, ("handover", "at"), ""),
    "a time of the hand-over that is no text": lambda j: bent(j, ("handover", "at"), 7),
    "no owner": lambda j: bent(j, ("owner",)),
    "an owner that is not the hand-over's identity": lambda j: bent(j, ("owner",), NINE),
    "a boolean for the sequence": lambda j: bent(j, ("seq",), True),
    "a negative revision": lambda j: bent(j, ("rev",), -1),
    "the revision as a text": lambda j: bent(j, ("rev",), "1"),
    "no published": lambda j: bent(j, ("published",)),
    "published that is no mapping": lambda j: bent(j, ("published",), "parked"),
    "a published state of another owner": lambda j: bent(j, ("published", "txt"), mover.txt(j["published"]["rev"], NINE, "parked", None)),
    "a published revision that is no number": lambda j: publishing(j, rev=True),
    "a published mode the plan does not have": lambda j: publishing(j, mode="asleep"),
    "a published state that is live without an address": lambda j: publishing(j, mode="live"),
    "a published address that is none": lambda j: publishing(j, mode="live", address="999.1.1.1"),
    "a published address that is no text": lambda j: publishing(j, mode="live", address=7),
    "no open": lambda j: bent(j, ("open",)),
    "an open change that is no mapping": lambda j: dict(j, open="c" * 32),
    "an open change without its claim": lambda j: dict(j, open={k: v for k, v in ENTRY.items() if k != "claim"}),
    "an open change whose claim is no identity": lambda j: dict(j, open=dict(ENTRY, claim="mine")),
    "an open change with the outcome of a closed one": lambda j: dict(j, open=dict(ENTRY, outcome="never_sent")),
    "an open change that says refused": lambda j: dict(j, open=dict(ENTRY, outcome="refused: InvalidChangeBatch")),
    "an open change that is accepted without its id": lambda j: dict(j, open=dict(ENTRY, outcome="accepted")),
    "an open change that is accepted with an empty id": lambda j: dict(j, open=dict(ENTRY, outcome="accepted", id="")),
    "an open change that is accepted with an id that is no text": lambda j: dict(j, open=dict(ENTRY, outcome="accepted", id=7)),
    "an open change that is not accepted and has an id": lambda j: dict(j, open=dict(ENTRY, id="/change/C0009")),
    "no done": lambda j: bent(j, ("done",)),
    "done that is no list": lambda j: dict(j, done={}),
    "a closed change without its claim": lambda j: dict(j, done=j["done"] + [{"outcome": "never_sent", "id": None}]),
    "a closed change with the outcome of an open one": lambda j: dict(j, done=j["done"] + [dict(ENTRY, outcome="dispatching")]),
    "a closed change whose outcome is no text": lambda j: dict(j, done=j["done"] + [dict(ENTRY, outcome=7)]),
}


@pytest.mark.parametrize("bend", sorted(NOT_WHOLE))
def test_a_reading_that_is_not_this_movers_whole_journal_is_evidence_for_no_receipt(bend):
    """A never-sent receipt whose claim is not there is handed in while the journal as read is not this mover's whole
    journal: it is not void, no fence is written, and the answer says nothing of where the claim is. The same for a
    receipt of a request that was sent: no `journal` that the owner could let go on. On the journal as it was the same
    receipt is fenced and void, so the bend was the only reason."""
    w, held, got, (version, journal, sent) = claiming(["unknown-lost"])
    receipt = got["receipt"]
    w.journal = NOT_WHOLE[bend](copy.deepcopy(journal))
    shown, saves = copy.deepcopy(w.journal), w.saves
    for handed in (receipt, dict(receipt, outcome="accepted", detail="/change/C0001"), dict(receipt, detail="InvalidChangeBatch")):
        answer = mover.step(w, None, receipt=handed)
        assert answer["state"] == "stopped" and "not this mover's whole journal" in answer["text"] and "journal" not in answer and "receipt" not in answer, (bend, answer)
        assert (w.version, w.journal, w.saves) == (version, shown, saves)
    w.journal = journal
    assert mover.step(w, None, receipt=receipt)["state"] == "void" and held.arrive() == "conflict" and len(w.sent) == sent


@pytest.mark.parametrize("version", [0, True, "3", None])
def test_a_version_that_is_no_whole_number_of_at_least_one_is_no_reading_of_a_journal(version):
    w, held, got, (real, journal, sent) = claiming(["unknown-lost"])
    w.version, saves = version, w.saves
    answer = mover.step(w, None, receipt=got["receipt"])
    assert answer["state"] == "stopped" and "not this mover's whole journal" in answer["text"] and "journal" not in answer and (w.saves, w.journal) == (saves, journal)
    w.version = real
    assert mover.step(w, None, receipt=got["receipt"])["state"] == "void"


FORMS = {
    "a state published before the mover kept its id and claim": lambda j: dict(j, published={k: j["published"][k] for k in ("txt", "address", "rev", "mode")}),
    "the owner's marker, which the mover does not know": lambda j: dict(j, active={"epoch": "e1", "at": "t"}),
    "a change that Route 53 refused": lambda j: dict(j, done=j["done"] + [dict(ENTRY, outcome="refused: InvalidChangeBatch")]),
    "an accepted change of another claim that is open": lambda j: dict(j, open=dict(ENTRY, outcome="accepted", id="/change/C0009")),
}


@pytest.mark.parametrize("form", sorted(FORMS))
def test_a_form_the_mover_wrote_and_a_member_it_does_not_know_are_its_whole_journal(form):
    """Trace 40, the other side: nothing is migrated and nothing is asked that the mover did not always write. The
    never-sent receipt is void behind its fence, as before, and the fence is the journal as read, unchanged."""
    w, held, got, (version, journal, sent) = claiming(["unknown-lost"])
    w.journal = FORMS[form](copy.deepcopy(journal))
    shown = copy.deepcopy(w.journal)
    answer = mover.step(w, None, receipt=got["receipt"])
    assert answer["state"] == "void" and answer["journal"] == {"where": "absent", "outcome": None, "id": None} and (w.version, w.journal) == (version + 1, shown)
    assert held.arrive() == "conflict" and len(w.sent) == sent


def test_the_first_claim_of_a_journal_with_nothing_published_yet_is_fenced_at_version_one():
    """The smallest whole journal: version 1, sequence and revision 0, nothing published, nothing open or closed."""
    w = World()
    assert [mover.step(w, ("parked", None))["state"] for _ in range(2)] == ["prepared", "marked"]
    assert (w.version, w.journal["published"], w.journal["seq"], w.journal["rev"]) == (1, None, 0, 0)
    held = HeldClaim(w)
    w.save_mode = ["unknown-lost"]
    got = mover.step(w, ("parked", None))
    assert got["state"] == "never-sent" and held.write is not None and w.version == 1
    assert mover.step(w, None, receipt=got["receipt"])["state"] == "void" and w.version == 2 and held.arrive() == "conflict" and w.sent == []


READ_BACK = {
    "the claim closed by another writer": lambda j, op: mover.close(dict(j, open=op), op, "never_sent", None, "meanwhile"),
    "a journal without its hand-over": lambda j, op: {k: v for k, v in j.items() if k != "handover"},
    "another zone's journal": lambda j, op: bent(j, ("handover", "zone"), "ZOTHER"),
    "a journal without its owner": lambda j, op: bent(j, ("owner",)),
    "another hand-over's journal for the same zone and name": lambda j, op: another_hand_over(j),
    "a journal with a closed change that has no claim": lambda j, op: dict(j, done=j["done"] + [{"outcome": "never_sent", "id": None}]),
    "the claim kept in a journal without its owner": lambda j, op: bent(dict(j, open=op, seq=op["seq"]), ("owner",)),
}


@pytest.mark.parametrize("shown", sorted(READ_BACK))
def test_the_claim_branch_fences_only_the_journal_it_began_with_whole_and_without_the_claim(shown):
    """The read-back after an unanswered claim write shows something that is not "the journal this call began with,
    whole, without the claim": the claim closed there, a journal that is not whole, another zone's, or ANOTHER
    hand-over's journal for the same zone and name (the journal the call began with supplies the
    identity). No fence and no closing is written on it, and the receipt that says nothing was sent goes back to the
    caller."""
    w = World()
    w.run(("parked", None))
    held, real, reads, saves = HeldClaim(w), w.load, [], w.saves

    def load():
        reads.append(1)
        version, journal = real()
        return (version, READ_BACK[shown](journal, dict(held.write[1]["open"]))) if len(reads) == 2 else (version, journal)      # the second read is the read-back
    w.load = load
    got = mover.step(w, ("live", IP))
    w.load = real
    assert got["state"] == "never-sent" and got["receipt"]["detail"] == mover.NEVER_SENT and len(reads) == 2 and w.saves == saves      # no write was made
    assert ("as this call found it" in got["text"]) == (shown != "the claim closed by another writer") and w.sent == w.sent[:1]
    assert mover.step(w, None, receipt=got["receipt"])["state"] == "void" and held.arrive() == "conflict"      # on the journal that is really there


SWAPPED = {"another hand-over's journal for the same zone and name": another_hand_over, "a journal without its owner": lambda j: bent(j, ("owner",)),
           "a journal whose open change has no claim": lambda j: dict(j, open={k: v for k, v in j["open"].items() if k != "claim"})}


@pytest.mark.parametrize("shown", sorted(SWAPPED))
def test_a_receipts_read_back_that_is_not_the_journal_the_call_began_with_gives_the_receipt_back(shown):
    """Trace 40, the read-back after a receipt's unanswered write (precisions 3 and 4): the journal read back is
    another hand-over's, or not whole. It is neither written, nor is the receipt called recorded, nor stopped with what
    that journal holds for its claim: the caller gets the receipt back, and no `journal`."""
    w = unanswered()
    receipt = {"claim": w.journal["open"]["claim"], "outcome": "accepted", "detail": "/change/C0001"}
    reads, saves = moved_at_the_read_back(w, SWAPPED[shown]), w.saves
    w.save_mode = ["unknown-lost"]
    got = mover.step(w, None, receipt=receipt, proof="insync")
    assert got["state"] == "receipt-unsaved" and got["receipt"] == receipt and "journal" not in got and "as this call found it" in got["text"]
    assert len(reads) == 2 and w.saves == saves + 1 and len(w.sent) == 1 and (w.journal.get("open") or {}).get("outcome") == "unanswered"      # the one write that was not answered, and none after the read-back


def test_the_call_that_sent_a_change_hands_its_receipt_back_when_the_journal_read_back_is_anothers():
    """The same in the mover's own send path: what Route 53 answered goes to the caller and into no other journal."""
    w = deaf(World())
    for _ in range(2):
        mover.step(w, ("live", IP), proof="insync")      # the hand-over's two steps
    reads = moved_at_the_read_back(w, another_hand_over)
    w.save_mode = ["ok", "unknown-lost"]                 # the claim is kept; the receipt's write is not answered
    got = mover.step(w, ("live", IP), proof="insync")
    assert got["state"] == "receipt-unsaved" and (got["receipt"]["outcome"], got["receipt"]["detail"]) == ("accepted", "/change/C0001") and "journal" not in got
    assert len(reads) == 2 and len(w.sent) == 1 and (w.journal["owner"], w.journal["open"]["outcome"]) == (NINE, "dispatching")      # nothing was written into the other journal


def test_an_identity_that_is_none_is_no_hand_over_also_when_the_owner_agrees_with_it():
    """The owner is the identity form the mover writes, 32 hex digits, and not any text that equals the
    hand-over's. With nothing published yet nothing else would show it."""
    w = World()
    assert [mover.step(w, ("parked", None))["state"] for _ in range(2)] == ["prepared", "marked"]
    HeldClaim(w)
    w.save_mode = ["unknown-lost"]
    receipt = mover.step(w, ("parked", None))["receipt"]
    journal = copy.deepcopy(w.journal)
    w.journal = dict(journal, owner="mine", handover=dict(journal["handover"], id="mine"))
    answer = mover.step(w, None, receipt=receipt)
    assert answer["state"] == "stopped" and "not this mover's whole journal" in answer["text"] and "journal" not in answer and w.version == 1
    w.journal = journal
    assert mover.step(w, None, receipt=receipt)["state"] == "void"


@pytest.mark.parametrize("shown", ["the hand-over it began with, under that hand-over's own owner", "the owner it began with, under that owner's own hand-over"])
def test_a_read_back_is_the_journal_the_call_began_with_only_with_the_same_hand_over_and_the_same_owner(shown):
    """The call begins with a journal whose owner (NINE) is not its hand-over's identity. A
    read-back that agrees with only one of the two is not that journal, also when it is whole in itself: no fence."""
    w = World()
    assert [mover.step(w, ("parked", None))["state"] for _ in range(2)] == ["prepared", "marked"]
    as_it_was = copy.deepcopy(w.journal)
    w.journal["owner"] = NINE
    held, real, reads, saves = HeldClaim(w), w.load, [], w.saves

    def load():
        reads.append(1)
        version, journal = real()
        if len(reads) == 2:                              # the read-back
            journal = as_it_was if shown.startswith("the hand-over") else another_hand_over(as_it_was)
        return version, journal
    w.load = load
    got = mover.step(w, ("parked", None))
    assert got["state"] == "never-sent" and got["receipt"]["detail"] == mover.NEVER_SENT and "as this call found it" in got["text"]
    assert held.write is not None and len(reads) == 2 and w.saves == saves and w.sent == []
