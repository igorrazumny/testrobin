"""REQ-594 step 6 part 4 (b), b2.1a: the store of the function that runs the owner (deploy/aws/lifecycle/owner_store.py),
TC-REQ-594-80. The adapter's contract, section 3 (the step 6 adapter design): every read
fresh, the step's decision, the two writes, and what the adapter refuses to write for the mover.

The table is a stand-in that evaluates the conditions this module uses as DynamoDB does, and fails one with botocore's
own ClientError. The mover is the REAL origin_mover (it has no I/O of its own); the name's side is a small Route 53.
"""
import copy
import importlib.util
import json
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

LIFE = Path(__file__).resolve().parents[2] / "deploy" / "aws" / "lifecycle"


def load(name):
    spec = importlib.util.spec_from_file_location(f"store_suite_{name}", LIFE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


store, owner, mover = load("owner_store"), load("owner"), load("origin_mover")
NAME, ZONE, MOVER_ID, IP = "origin.app.testrobin.ai.", "Z1", "a" * 32, "18.117.5.9"


class Table:
    """get_item and update_item on the one item. mode, per update: ok | raise-before (not applied, no answer) |
    lost-after (applied, no answer)."""

    def __init__(self, state, journal, owner_version=7, journal_version=10):
        self.item, self.reads, self.writes, self.mode, self.before_read = {"pk": {"S": "app"}}, 0, [], [], None
        self.attempts = 0                                # updates asked of the table, applied or not
        self.put(store.OWNER, store.OWNER_VERSION, state, owner_version)
        self.put(store.JOURNAL, store.JOURNAL_VERSION, journal, journal_version)

    def put(self, name, version, value, n):
        if value is not None:
            self.item[name], self.item[version] = {"S": json.dumps(value, sort_keys=True)}, {"N": str(n)}

    def value(self, name):
        return json.loads(self.item[name]["S"])

    def number(self, name):
        return int(self.item[name]["N"])

    def get_item(self, TableName, Key, ConsistentRead):
        assert ConsistentRead is True and Key == store.KEY
        self.reads += 1
        if self.before_read:
            hook, self.before_read = self.before_read, None
            hook(self)
        return {"Item": copy.deepcopy(self.item)}

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues, ReturnValues):
        assert ReturnValues == "NONE" and Key == store.KEY and UpdateExpression.startswith("SET ")
        self.attempts += 1
        mode = self.mode.pop(0) if self.mode else "ok"
        if mode == "raise-before":
            raise TimeoutError("no answer")
        names, values = ExpressionAttributeNames, ExpressionAttributeValues
        for clause in ConditionExpression.split(" AND "):
            left, right = clause.split(" = ")
            if self.item.get(names[left]) != values[right]:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"}}, "UpdateItem")
        for part in UpdateExpression[4:].split(", "):
            left, right = part.split(" = ")
            self.item[names[left]] = copy.deepcopy(values[right])
        self.writes.append(sorted(names.values()))
        if mode == "lost-after":
            raise TimeoutError("the answer was lost")


class Names:
    """The name's side of the mover's env: Route 53's listing, one request per change, its status, the hand-over's mark."""
    zone, name = ZONE, NAME

    def __init__(self, sets):
        self.sets, self.sent, self.ids, self.status = sets, [], 0, "INSYNC"

    def listing(self):
        return copy.deepcopy(self.sets)

    def send(self, batch):
        self.sent.append(batch)
        for change in batch["Changes"]:
            if change["Action"] == "DELETE":
                self.sets.remove(change["ResourceRecordSet"])
            else:
                self.sets.append(change["ResourceRecordSet"])
        return "accepted", f"/change/C{len(self.sent):04d}"

    def change_status(self, change):
        return self.status

    def mark_read(self):
        return MOVER_ID

    def new_id(self):
        self.ids += 1
        return f"{self.ids:032x}"

    def now(self):
        return "2026-12-02T10:00:00Z"


def journal(mode="parked", address=None, rev=8, **more):
    txt = mover.txt(rev, MOVER_ID, mode, address)
    return {"handover": {"id": MOVER_ID, "zone": ZONE, "name": NAME, "setup": '"v=1 rev=0 owner=setup-04b930b44f77aeb0 mode=parked target=none"', "at": "t"}, "owner": MOVER_ID, "seq": 8, "rev": rev,
            "active": {"epoch": "e1", "at": "t"}, "open": None, "done": [],
            "published": {"txt": txt, "address": address, "rev": rev, "mode": mode, "id": "/change/C0000", "claim": "b" * 32, "confirmed": "insync"}, **more}


def state(phase="publishing", **more):
    return {"epoch": "e1", "phase": phase, "task": "arn:task/1", "address": IP, "held": None, **more}


def world(phase="publishing", published="parked"):
    j = journal(published, IP if published == "live" else None)
    return Table(state(phase), j), Names(mover.pair(NAME, j["published"]["txt"], j["published"]["address"]))


def step(table, names):
    return store.Step(table, "testrobin-lifecycle", names, owner, mover)


def open_claim(table, claim="c" * 32):
    """Put an open, unrecorded claim into the journal, as an earlier step left it."""
    j = table.value(store.JOURNAL)
    j.update(seq=9, open={"seq": 9, "claim": claim, "marker": "m", "batch": {"Changes": []}, "before": {"txt": j["published"]["txt"], "address": None},
                          "want": {"txt": mover.txt(9, MOVER_ID, "live", IP), "address": IP, "rev": 9, "mode": "live"}, "outcome": "dispatching", "id": None, "claimed": "t"})
    table.put(store.JOURNAL, store.JOURNAL_VERSION, j, table.number(store.JOURNAL_VERSION))
    return claim


def test_every_read_is_fresh_so_a_claim_that_was_kept_is_found_and_closed_as_never_sent():
    """Trace 13. The claim's write is applied and its answer lost: the mover's read-back must see the item as it is."""
    table, names = world()
    table.mode = ["lost-after"]
    s = step(table, names)
    s.owner_load()
    got = mover.step(s.mover_env(), ("live", IP), proof="insync")
    assert got["state"] == "never-sent" and "receipt" not in got and names.sent == [] and table.reads >= 3
    closed = table.value(store.JOURNAL)
    assert closed["open"] is None and closed["done"][-1]["outcome"] == "never_sent" and closed["published"]["mode"] == "parked"
    s = step(table, names)
    s.owner_load()
    assert mover.step(s.mover_env(), ("live", IP), proof="insync")["state"] == "sent" and len(names.sent) == 1


@pytest.mark.parametrize("stale", [store.OWNER_VERSION, store.JOURNAL_VERSION])
def test_the_owners_save_loses_under_either_stale_version(stale):
    """Trace 1, both ways: the save is conditional on the owner's version as passed AND on the journal's as the step knows it."""
    table, names = world()
    s = step(table, names)
    version, read = s.owner_load()
    table.item[stale] = {"N": str(table.number(stale) + 1)}            # another writer, after this step's read
    before = copy.deepcopy(table.item)
    assert s.owner_save(version, dict(read, phase="proving")) == "conflict" and table.item == before and table.writes == []
    assert step(table, names).owner_save(7, read) == "conflict"       # and a step that has read nothing writes nothing


def consume(table, names, bump=False):
    """The real mover publishes the name over as many steps as it takes; then the owner's consuming save."""
    for _ in range(6):
        s = step(table, names)
        version, read = s.owner_load()
        got = mover.step(s.mover_env(), ("live", IP), proof="insync")
        if got["state"] == "done":
            break
    assert got["state"] == "done" and got["evidence"]["version"] == table.number(store.JOURNAL_VERSION)
    if bump:
        table.item[store.JOURNAL_VERSION] = {"N": str(table.number(store.JOURNAL_VERSION) + 1)}
    return s.owner_save(version, dict(read, phase="proving", name=owner.name_proof(got, ("live", IP)))), got


def test_a_consumed_done_is_saved_under_the_journal_version_its_evidence_carries():
    """Traces 2 and 17: the transition that records `name` is conditional on that very version."""
    table, names = world()
    saved, got = consume(table, names)
    kept = table.value(store.OWNER)
    assert saved == "ok" and kept["phase"] == "proving" and kept["name"] == got["evidence"] and table.number(store.OWNER_VERSION) == 8
    assert table.writes[-1] == sorted([store.OWNER, store.OWNER_VERSION, store.JOURNAL_VERSION])     # both versions named in that write
    table, names = world()
    s = step(table, names)
    version, read = s.owner_load()
    s.mover_load()                                                     # the step knows the journal's version, and the evidence names another
    stale = dict(got["evidence"], version=got["evidence"]["version"] + 5)
    assert s.owner_save(version, dict(read, phase="proving", name=stale)) == "conflict" and table.value(store.OWNER)["phase"] == "publishing"
    claimed = dict(table.value(store.JOURNAL), seq=9, open=CLAIM)
    assert store.kind_of(table.value(store.JOURNAL), claimed, mover.KEEP) == "claim"
    asked = table.attempts
    assert s.mover_save(99, claimed) == "conflict" and table.attempts == asked                # not the version this step read: not even asked
    table, names = world()
    saved, _ = consume(table, names, bump=True)                       # another writer raised the journal's version in between
    assert saved == "conflict" and table.value(store.OWNER)["phase"] == "publishing" and table.number(store.OWNER_VERSION) == 7


def test_a_later_read_never_becomes_the_authority_of_an_old_decision():
    """Trace 16: the step decides on owner version 7 in parking; the owner is moved to version 8 in
    publishing under it; the mover's own read shows 8. The old park is not claimed and not sent."""
    table, names = world(phase="parking", published="live")
    s = step(table, names)
    assert s.owner_load()[0] == 7 and s.decision == {"version": 7, "epoch": "e1", "phase": "parking", "target": ("parked", None)}
    table.before_read = lambda t: t.put(store.OWNER, store.OWNER_VERSION, state("publishing"), 8)
    before = table.number(store.JOURNAL_VERSION)
    got = mover.step(s.mover_env(), ("parked", None), proof="insync")
    assert got["state"] == "conflict" and s.moved and names.sent == [] and table.number(store.JOURNAL_VERSION) == before
    assert table.value(store.JOURNAL)["open"] is None and table.writes == []


@pytest.mark.parametrize("phase, want", [("awake", ("live", IP)), ("waiting", ("live", IP)), ("publishing", ("parked", None)), ("parking", ("live", IP))])
def test_a_new_claim_needs_the_decisions_phase_and_that_phases_target(phase, want):
    table, names = world(phase=phase, published="live" if want[0] == "parked" else "parked")
    s = step(table, names)
    s.owner_load()
    assert mover.step(s.mover_env(), want, proof="insync")["state"] == "conflict" and names.sent == [] and table.writes == []


def test_a_new_claim_is_also_conditional_on_the_owners_version_in_the_write_itself():
    table, names = world()
    s = step(table, names)
    s.owner_load()
    assert mover.step(s.mover_env(), ("live", IP), proof="insync")["state"] == "sent"
    assert table.writes[0] == sorted([store.OWNER_VERSION, store.JOURNAL, store.JOURNAL_VERSION])    # the claim: both versions
    assert table.writes[1] == sorted([store.JOURNAL, store.JOURNAL_VERSION])                          # its receipt: the journal's alone


@pytest.mark.parametrize("phase", ["awake", "asleep", "halted", "proving"])
def test_a_receipt_for_an_existing_claim_is_recorded_in_every_phase(phase):
    table, names = world(phase=phase)
    claim = open_claim(table)
    s = step(table, names)
    s.owner_load()
    got = mover.step(s.mover_env(), None, receipt={"claim": claim, "outcome": "accepted", "detail": "/change/C0007"})
    assert got["state"] == "recorded" and table.value(store.JOURNAL)["open"]["id"] == "/change/C0007" and table.writes == [sorted([store.JOURNAL, store.JOURNAL_VERSION])]


def unknown_journal(phase="publishing"):
    """A step whose journal write was not answered twice: it holds a receipt and does not know the journal's version."""
    table, names = world(phase=phase)
    claim = open_claim(table)
    s = step(table, names)
    version, read = s.owner_load()
    table.mode = ["raise-before", "raise-before"]
    receipt = {"claim": claim, "outcome": "accepted", "detail": "/change/C0007"}
    got = mover.step(s.mover_env(), None, receipt=receipt)
    assert got["state"] == "receipt-unsaved" and got["receipt"] == receipt and s.journal is store.UNKNOWN and table.writes == []
    return table, s, version, read, receipt


def test_with_the_journals_version_unknown_only_a_save_that_changes_held_alone_is_sent():
    """Trace 19 (and 14): the one validated exception, on the owner's version alone; every other save is not sent."""
    table, s, version, read, receipt = unknown_journal()
    asked = table.attempts
    for name in ({"version": None}, {}, {"version": True}, {"version": 0}, {"version": "10"}):      # no version is never a permission
        assert s.owner_save(version, dict(read, phase="proving", name=name)) == "conflict"
    assert s.owner_save(version, dict(read, held=receipt, phase="halted")) == "conflict" and table.writes == [] and table.attempts == asked
    assert s.owner_save(version, dict(read)) == "conflict" and table.writes == []                 # nothing to keep: no such save
    assert s.owner_save(version, dict(read, held=receipt)) == "ok"
    assert table.writes == [sorted([store.OWNER, store.OWNER_VERSION])] and table.value(store.OWNER)["held"] == receipt
    later = step(table, Names([]))                                    # a later invocation, with nothing in memory, finds it
    assert later.owner_load() == (version + 1, dict(read, held=receipt))


J = journal()
CLAIM = {"seq": 9, "claim": "c" * 32, "marker": "m", "batch": {}, "before": {}, "want": {"txt": "T9", "address": IP, "rev": 9, "mode": "live"},
         "outcome": "dispatching", "id": None, "claimed": "t"}
OPEN = dict(J, seq=9, open=CLAIM)
DONE = dict(CLAIM, outcome="accepted", id="/change/C1", confirmed="insync", closed="t")
ACCEPTED = dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1"))
UNANSWERED = dict(OPEN, open=dict(CLAIM, outcome="unanswered"))


def closing(entry=None, published=None):
    """The confirmed closing of ACCEPTED, bent in one place."""
    was = dict(CLAIM["want"], id="/change/C1", claim="c" * 32, confirmed="insync")
    return dict(OPEN, open=None, done=[dict(DONE, **(entry or {}))], rev=9, published=dict(was, **(published or {})))


KINDS = [
    ("a new claim", J, OPEN, "claim"),
    ("a claim that skips a number", J, dict(OPEN, seq=10), None),
    ("a claim that also rewrites what is published", J, dict(OPEN, published=None), None),
    ("a claim that is already recorded", J, dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1")), None),
    ("its receipt", OPEN, dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1")), "same"),
    ("a receipt that changes what the claim wanted", OPEN, dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1", want={})), None),
    ("another claim in its place", OPEN, dict(OPEN, open=dict(CLAIM, claim="d" * 32)), None),
    ("a second receipt over a recorded one", dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1")), dict(OPEN, open=dict(CLAIM, outcome="unanswered")), None),
    ("its closing as never sent", OPEN, dict(OPEN, open=None, done=[dict(CLAIM, outcome="never_sent", confirmed=None, closed="t")]), "same"),
    ("its closing as confirmed", dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1")),
     dict(OPEN, open=None, done=[DONE], rev=9, published=dict(CLAIM["want"], id="/change/C1", claim="c" * 32, confirmed="insync")), "same"),
    ("a closing that publishes something else", dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1")),
     dict(OPEN, open=None, done=[DONE], rev=9, published=dict(CLAIM["want"], address="1.2.3.4", id="/change/C1", claim="c" * 32, confirmed="insync")), None),
    ("a closing of another claim", OPEN, dict(OPEN, open=None, done=[dict(CLAIM, claim="d" * 32, outcome="never_sent", confirmed=None)]), None),
    ("a closing that rewrites the history", dict(OPEN, done=[{"claim": "e" * 32}]), dict(OPEN, open=None, done=[dict(CLAIM, outcome="never_sent", confirmed=None)]), None),
    ("the active marker taken away", J, {k: v for k, v in OPEN.items() if k != "active"}, None),
    ("its closing as refused", OPEN, dict(OPEN, open=None, done=[dict(CLAIM, outcome="refused: InvalidChangeBatch", confirmed=None, closed="t")]), "same"),
    ("a refusal that carries a confirmation", OPEN, dict(OPEN, open=None, done=[dict(CLAIM, outcome="refused: X", confirmed="insync", closed="t")]), None),
    ("a receipt accepted without an id", OPEN, dict(OPEN, open=dict(CLAIM, outcome="accepted", id=None)), None),
    ("a closing that changes what the operation wanted", ACCEPTED, closing(entry={"want": {}}), None),
    ("a closing that replaces its batch", ACCEPTED, closing(entry={"batch": {"x": 1}}), None),
    ("a closing that changes its marker", ACCEPTED, closing(entry={"marker": "other"}), None),
    ("a closing that changes its sequence", ACCEPTED, closing(entry={"seq": 10}), None),
    ("an accepted operation closed as never sent and still published", ACCEPTED, closing(entry={"outcome": "never_sent"}), None),
    ("a closing that drops the operation's id", ACCEPTED, closing(entry={"id": None}), None),
    ("a closing that publishes another change id", ACCEPTED, closing(published={"id": "/change/C2"}), None),
    ("a closing with an invented confirmation", ACCEPTED, closing(entry={"confirmed": "trust me"}, published={"confirmed": "trust me"}), None),
    ("the hand-over changed", J, dict(OPEN, handover={}), None),
    ("its later acceptance, over a receipt that said unanswered", UNANSWERED, ACCEPTED, "same"),
    ("a later acceptance without an id", UNANSWERED, dict(OPEN, open=dict(CLAIM, outcome="accepted", id=None)), None),
    ("a later acceptance that changes what the claim wanted", UNANSWERED, dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C1", want={})), None),
    ("a later refusal that closes an unanswered claim", UNANSWERED, dict(OPEN, open=None, done=[dict(CLAIM, outcome="refused: InvalidChangeBatch", confirmed=None, closed="t")]), "same"),
    ("an unanswered claim closed as never sent", UNANSWERED, dict(OPEN, open=None, done=[dict(CLAIM, outcome="never_sent", confirmed=None, closed="t")]), None),
    ("an unanswered claim closed as refused because never sent", UNANSWERED,
     dict(OPEN, open=None, done=[dict(CLAIM, outcome="refused: never sent by its caller: late", confirmed=None, closed="t")]), None),
    ("an unanswered claim made unrecorded again", UNANSWERED, OPEN, None),
    ("an unanswered receipt written again", UNANSWERED, dict(OPEN, open=dict(CLAIM, outcome="unanswered"), rev=J["rev"]), None),
    ("an accepted claim given another id", ACCEPTED, dict(OPEN, open=dict(CLAIM, outcome="accepted", id="/change/C2")), None),
    ("an accepted claim closed as refused", ACCEPTED, dict(OPEN, open=None, done=[dict(CLAIM, outcome="refused: X", id="/change/C1", confirmed=None, closed="t")]), None),
    ("nothing", J, J, None),
]


@pytest.mark.parametrize("what, before, after, kind", KINDS, ids=[k[0] for k in KINDS])
def test_a_mover_write_is_a_new_claim_an_update_of_the_same_claim_or_refused(what, before, after, kind):
    assert store.kind_of(before, after, mover.KEEP) == kind
    table, names = world()
    table.put(store.JOURNAL, store.JOURNAL_VERSION, before, 10)
    s = step(table, names)
    s.owner_load()
    s.mover_load()
    said = s.mover_save(10, after)
    assert (said == "ok") == (kind is not None) and (table.writes == []) == (kind is None)


def test_what_does_not_read_as_the_two_values_stops_the_caller_that_asked():
    table, names = world()
    table.item[store.OWNER] = {"S": "not json"}
    with pytest.raises(owner.Unreadable, match="the owner's state does not read"):
        step(table, names).owner_load()
    with pytest.raises(mover.Unreadable, match="the owner's state does not read"):
        step(table, names).mover_load()
    table, names = world()
    del table.item[store.OWNER], table.item[store.OWNER_VERSION]
    table.put(store.JOURNAL, store.JOURNAL_VERSION, {k: v for k, v in journal().items() if k != "active"}, 10)      # never activated
    s = step(table, names)
    assert s.owner_load() == (None, None) and s.decision is None and s.owner_save(1, state()) == "conflict"
    with pytest.raises(mover.Unreadable, match="active marker"):          # readable as inactive; never for the mover's change
        step(table, names).mover_load()
    table, names = world()
    table.put(store.JOURNAL, store.JOURNAL_VERSION, {k: v for k, v in journal().items() if k != "active"}, 10)
    with pytest.raises(mover.Unreadable, match="active marker"):
        step(table, names).mover_load()
    table.get_item = lambda **_: (_ for _ in ()).throw(ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "GetItem"))
    with pytest.raises(owner.Unreadable, match="ProvisionedThroughputExceededException"):
        step(table, names).owner_load()
    env = step(*world()).mover_env()
    with pytest.raises(mover.Unreadable):
        env.servers()
    with pytest.raises(mover.Unreadable):
        env.mark_create("x")


def test_an_unanswered_save_of_the_owner_is_unknown_and_its_version_is_still_this_steps_own_at_the_next_read():
    table, names = world()
    s = step(table, names)
    version, read = s.owner_load()
    table.mode = ["lost-after"]
    assert s.owner_save(version, dict(read, phase="proving")) == "unknown" and s.expected == {7, 8}
    assert s.owner_load()[0] == 8 and not s.moved and s.expected == {8}                     # kept: found by reading, and not "another writer"
    assert s.decision["version"] == 7                                  # a later read of the owner is no new decision
    assert s.owner_save(7, read) == "conflict" and s.owner_save(8, dict(read, phase="opening")) == "ok"
    assert s.owner_save(9, dict(read, phase="awake")) == "ok" and table.number(store.OWNER_VERSION) == 10      # its own write is its next version
    assert s.owner_save(True, read) == "conflict"                    # a version that is no number of this step's


INCOHERENT = {
    "no journal": lambda t: (t.item.pop(store.JOURNAL), t.item.pop(store.JOURNAL_VERSION)),
    "a journal without the marker": lambda t: t.put(store.JOURNAL, store.JOURNAL_VERSION, {k: v for k, v in journal().items() if k != "active"}, 10),
    "a marker that is false": lambda t: t.put(store.JOURNAL, store.JOURNAL_VERSION, journal(active=False), 10),
    "an empty marker": lambda t: t.put(store.JOURNAL, store.JOURNAL_VERSION, journal(active={}), 10),
    "another owner's epoch": lambda t: t.put(store.JOURNAL, store.JOURNAL_VERSION, journal(active={"epoch": "another", "at": "t"}), 10),
    "a marker and no owner": lambda t: (t.item.pop(store.OWNER), t.item.pop(store.OWNER_VERSION)),
    "an owner without an epoch": lambda t: t.put(store.OWNER, store.OWNER_VERSION, {k: v for k, v in state().items() if k != "epoch"}, 7),
}


@pytest.mark.parametrize("what", list(INCOHERENT))
def test_an_item_that_is_not_one_activation_is_read_for_no_action(what):
    """The owner's state with its epoch, the journal, and the journal's marker naming that
    very epoch are ONE activation or nothing is read for an action. The real mover through such a step sends nothing."""
    table, names = world()
    INCOHERENT[what](table)
    with pytest.raises(owner.Unreadable, match="one activation"):
        step(table, names).owner_load()
    with pytest.raises(mover.Unreadable, match="one activation"):
        step(table, names).mover_load()
    got = mover.step(step(table, names).mover_env(), ("live", IP), proof="insync")
    assert got["state"] == "stopped" and names.sent == [] and table.attempts == 0
