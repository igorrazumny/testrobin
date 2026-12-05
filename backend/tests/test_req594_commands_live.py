"""REQ-594 step 6 part 4 (d): make sleep and make wake with an active owner (deploy/aws/lifecycle/commands.py, its live
mode; the wake commands' contract, the step 6 wake commands design v .4, sections 2 and 5;
TC-REQ-594-90). On the operator commands' own stand-in (backend/tests/test_req594_operator_commands.py), extended with
the owner's state on the item app as a script of readings (the mode's read is the first), the live transaction's
condition and ADD, and the owner's nudge. The watch's cadence and bound are made short here.
"""
import io
import json
import time

import pytest

from backend.tests.test_req594_operator_commands import calls, cmd, main, state, table, transactions, world  # noqa: F401

EPOCH = "e" * 32
WAY_BACK = "the way back is in force: the edge does not use the origin name"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(cmd, "WATCH_EVERY", 0)
    monkeypatch.setattr(cmd, "WATCH_SECONDS", 1.5)


def owner(phase="awake", done=(), cycle=None, served=0, pending=0, **more):
    return dict({"epoch": EPOCH, "phase": phase, "task": "arn:task/1", "start": "s1", "definition": "testrobin:66", "address": "1.2.3.4",
                 "gate": {"admission": "open", "seq": 2}, "wake": {"pending": pending, "served": served}, "sleep_seen": 0,
                 "back_seen": 0, "open": None, "cycle": cycle, "deadline": None, "done": list(done)}, **more)


def entry(what, **more):
    return dict({"what": what, "at": time.time()}, **more)


def sleeping(seq=1):
    return {"kind": "sleep", "seq": seq, "began": time.time()}


def active(world, *readings, **more):
    """An owner is active: its state at each read of app, in turn (the last repeats)."""
    state(world, app_script=list(readings), **more)


def update_of(tx):
    return next(w["Update"] for w in tx if "Update" in w)


def receipt_of(tx):
    return next(w["Put"] for w in tx if "Put" in w)


def nudges(world):
    return [c for c in calls(world, "lambda invoke") if c[c.index("--function-name") + 1] == "testrobin-owner"]


# --- the mode (section 2) --------------------------------------------------------------------------------------------

def test_with_an_active_owner_status_names_make_owner_and_writes_nothing(world, capsys):
    active(world, owner())
    code, out, err = main(capsys, "status")
    assert code == 0 and "the status is make owner ARGS=--status" in out and transactions(world) == []


@pytest.mark.parametrize("how", ["partial", "unreadable", "garbled"])
def test_an_activation_that_does_not_read_as_one_or_none_refuses_with_nothing_written(world, capsys, how):
    if how == "partial":                                 # an owner without the journal's marker: no coherent activation
        state(world, items={"app": {"pk": {"S": "app"}, "owner": {"S": json.dumps(owner())}, "owner_version": {"N": "7"}}})
    elif how == "unreadable":
        state(world, unreadable=["app"])
    else:
        state(world, items={"app": {"pk": {"S": "app"}, "owner": {"S": "{not json"}, "owner_version": {"N": "7"},
                                    "origin_journal": {"S": json.dumps({"active": {"epoch": EPOCH}})}, "origin_version": {"N": "3"}}})
    for argv in (["sleep"], ["wake"], ["status"]):
        code, out, err = main(capsys, *argv)
        assert code == 1 and "whether an owner is active is not known" in err and "nothing was written" in err, argv
    assert transactions(world) == [] and nudges(world) == []


def test_hold_and_a_forced_sleep_are_refused_live_with_nothing_written(world, capsys, monkeypatch):
    active(world, owner())
    code, out, err = main(capsys, "hold", "3")
    assert code == 1 and "make hold is not in the first cycle" in err and "nothing was written" in err

    class Terminal(io.StringIO):
        def isatty(self):
            return True
    monkeypatch.setattr(cmd.sys, "stdin", Terminal())
    asked = []
    monkeypatch.setattr(cmd, "ask", lambda prompt: asked.append(prompt) or "end runs")
    code, out, err = main(capsys, "sleep", "--force")
    assert code == 1 and "make sleep ARGS=--force is not in the first cycle" in err and asked == []
    assert transactions(world) == [] and nudges(world) == []


def test_every_read_of_app_is_strongly_consistent(world, capsys):
    """The mode's read and each watch reading of app are one strongly consistent read each (section 2)."""
    active(world, owner("asleep"), owner("asleep", done=[entry("already asleep", seq=1)]))
    assert main(capsys, "sleep")[0] == 0
    reads = [c for c in calls(world, "dynamodb get-item") if json.loads(c[c.index("--key") + 1])["pk"]["S"] == "app"]
    assert len(reads) >= 2 and all("--consistent-read" in c for c in reads), reads


def test_live_sleep_asks_no_reconciler_and_judges_no_work(world, capsys):
    active(world, owner("asleep"), owner("asleep", done=[entry("already asleep", seq=1)]))
    code, out, err = main(capsys, "sleep")
    assert code == 0, err
    asked = [c[c.index("--function-name") + 1] for c in calls(world, "lambda invoke")]
    assert asked == ["testrobin-owner"]                  # the nudge alone; the reconciler is not invoked


# --- the writes (5.1) ------------------------------------------------------------------------------------------------

def test_the_first_operator_write_on_a_wake_only_item_is_conditional_on_seq_and_keeps_wake_pending(world, capsys):
    state(world, items={"intent#live": {"pk": {"S": "intent#live"}, "wake_pending": {"N": "3"}}})
    active(world, owner("asleep"), owner("asleep", done=[entry("already asleep", seq=1)]))
    code, out, err = main(capsys, "sleep")
    assert code == 0, err
    tx, = transactions(world)
    update = update_of(tx)
    assert update["Key"] == {"pk": {"S": "intent#live"}} and update["ConditionExpression"] == "attribute_not_exists(#seq)"
    assert update["UpdateExpression"] == "SET #seq = :new, #op = :op"
    item = table(world)["intent#live"]
    assert item["seq"] == 1 and item["wake_pending"] == 3 and item["op"]["kind"] == "sleep" and item["op"]["seq"] == 1
    assert item["op"]["force"] is False
    receipt = table(world)[receipt_of(tx)["Item"]["pk"]["S"]]
    assert receipt["mode"] == "live" and receipt["item"] == "intent#live" and receipt["seq"] == 1
    assert "written: intent 1: sleep" in out and "(live)" in out


def test_make_wake_adds_one_inside_its_transaction_and_a_lost_answer_is_decided_by_the_receipt(world, capsys):
    state(world, tx=["lost"], items={"intent#live": {"pk": {"S": "intent#live"}, "wake_pending": {"N": "2"}, "seq": {"N": "4"},
                                                     "op": cmd.rec.typed({"kind": "back", "seq": 4, "at": time.time(), "by": "x", "id": "b4"})}})
    active(world, owner("awake", served=2, pending=2), owner("awake", served=3, pending=3))
    code, out, err = main(capsys, "wake")
    assert code == 0, err
    tx, = transactions(world)                            # applied once: its answer was lost and its receipt said so
    update = update_of(tx)
    assert update["UpdateExpression"] == "SET #seq = :new, #op = :op ADD #wake :one" and update["ConditionExpression"] == "#seq = :seq"
    assert table(world)["intent#live"]["wake_pending"] == 3 and table(world)["intent#live"]["seq"] == 5
    assert "recorded by an earlier attempt of this command" in out and "awake (wake 3 served" in out


def test_two_attempts_after_contention_apply_the_intent_and_the_add_once(world, capsys):
    state(world, tx=["lost-unapplied-then-intervene"], items={"intent#dry-run": {"pk": {"S": "intent#dry-run"}, "seq": {"N": "0"}}})
    active(world, owner("awake", served=0), owner("awake", served=1, pending=1))
    code, out, err = main(capsys, "wake")
    assert code == 0, err
    applied = [tx for tx in transactions(world) if update_of(tx)["Key"] == {"pk": {"S": "intent#live"}}]
    assert len(applied) == 2 and table(world)["intent#live"]["wake_pending"] == 1     # the first was not applied; the second was


def test_the_nudge_follows_the_write_once_and_a_failed_one_changes_nothing(world, capsys):
    active(world, owner("asleep"), owner("asleep", done=[entry("already asleep", seq=1)]), owner_invoke=["throttle"])
    code, out, err = main(capsys, "sleep")
    assert code == 0 and "the owner was not nudged" in out and "next scheduled run" in out
    nudge, = nudges(world)
    assert nudge[nudge.index("--invocation-type") + 1] == "Event" and json.loads(nudge[nudge.index("--payload") + 1]) == {"nudge": "lifecycle-commands"}
    assert len(transactions(world)) == 1


# --- the watch: make sleep (5.3) -------------------------------------------------------------------------------------

@pytest.mark.parametrize("readings, code, said", [
    ([owner("awake"), owner("closing", cycle=sleeping()), owner("asleep", done=[entry("asleep", cycle=sleeping())])], 0,
     ["intent 1 is being carried out: phase closing", "intent 1 completed: asleep at", "current phase asleep"]),
    ([owner("awake"), owner("starting", done=[entry("asleep", cycle=sleeping())])], 0,                 # woken again before the read
     ["intent 1 completed: asleep at", "current phase starting"]),
    ([owner("asleep"), owner("asleep", done=[entry("already asleep", seq=1)])], 0, ["intent 1 acknowledged: already asleep at", "current phase asleep"]),
    ([owner("awake"), owner("reopening", done=[entry("sleep refused", why="the app counts work", seq=1)])], 1,
     ["intent 1 refused at", "the app counts work; current phase reopening"]),
    ([owner("awake"), owner("awake", done=[entry("sleep refused", why="the app counts work", seq=1)])], 1, ["current phase awake"]),   # after the reopen
    ([owner("awake", route="alb"), owner("awake", route="alb", done=[entry("sleep refused", why=WAY_BACK, seq=1)])], 1, [WAY_BACK]),
])
def test_each_ending_of_the_sleep_is_said_with_the_present_phase(world, capsys, readings, code, said):
    active(world, *readings)
    got, out, err = main(capsys, "sleep")
    assert got == code, out + err
    for text in said:
        assert text in out, (text, out)
    assert all("(read " in line for line in out.splitlines() if line.startswith("intent 1 "))   # tied to a reading


def test_a_later_intent_is_information_and_a_late_claim_of_the_earlier_one_is_still_seen(world, capsys):
    active(world, owner("awake"), owner("awake"), owner("awake"), owner("closing", cycle=sleeping()),
           owner("asleep", done=[entry("asleep", cycle=sleeping())]), later_at_app_read=2)
    code, out, err = main(capsys, "sleep")
    assert code == 0, err
    later, claimed, done = (out.index(text) for text in ("intent 2 is the latest; 1 was not observed claimed",
                                                          "intent 1 is being carried out", "intent 1 completed"))
    assert later < claimed < done


def test_at_the_bound_a_claimed_sleep_is_pending_with_what_is_open(world, capsys):
    active(world, owner("awake"), owner("closing", cycle=sleeping(), open={"id": "g1", "kind": "gate", "commands": []}))
    code, out, err = main(capsys, "sleep")
    assert code == 2 and "PENDING after" in out and "the owner's phase closing" in out and "its open operation gate g1" in out
    assert "intent 1 is being carried out at the last reading" in out


def test_at_the_bound_a_sleep_not_observed_claimed_is_not_called_expired(world, capsys):
    active(world, owner("awake"))
    code, out, err = main(capsys, "sleep")
    assert code == 2 and "intent 1 was not observed claimed at the last reading" in out and "its window ends at" in out
    assert "expired" not in out and "make owner ARGS=--status" in out


def test_an_entry_of_another_sleep_is_not_this_sleeps_end(world, capsys):
    """Only this intent's own entry ends the watch: an asleep of another cycle, and an acknowledgement or a refusal of
    another sequence, are history of other intents (section 5.3)."""
    other = [entry("asleep", cycle=sleeping(seq=0)), entry("asleep", cycle={"kind": "wake", "seq": 1}),
             entry("already asleep", seq=0), entry("sleep refused", why="the app counts work", seq=2)]
    for one in other:
        assert cmd.of_sleep(1, {"done": [one]}) == (None, None), one
    active(world, owner("awake"), owner("awake", done=other))
    code, out, err = main(capsys, "sleep")
    assert code == 2 and "intent 1 completed" not in out and "intent 1 acknowledged" not in out and "intent 1 refused" not in out
    assert "intent 1 was not observed claimed at the last reading" in out


def test_a_reading_without_an_owner_is_said_and_the_watch_goes_on(world, capsys):
    """app holding no owner at a watch reading is no state of this owner: said, and the watch goes on (section 5.3)."""
    active(world, owner("asleep"), None, owner("asleep", done=[entry("already asleep", seq=1)]))
    code, out, err = main(capsys, "sleep")
    assert code == 0, out + err
    assert "the item app holds no owner at this reading" in out and "the watch goes on" in out
    assert "intent 1 acknowledged: already asleep at" in out


def test_a_reading_that_fails_is_said_and_the_watch_goes_on(world, capsys):
    active(world, owner("asleep"), unreadable_after={"app": 1})
    code, out, err = main(capsys, "sleep")
    assert code == 2 and "the owner's state could not be read" in out and "the watch goes on" in out
    assert "PENDING: the owner's state could not be read" in out


# --- the watch: make wake (5.3) --------------------------------------------------------------------------------------

def test_make_wake_ends_when_the_owner_serves_its_number_while_awake(world, capsys):
    active(world, owner("asleep"), owner("starting", pending=1), owner("awake", served=1, pending=1))
    code, out, err = main(capsys, "wake")
    assert code == 0 and "wake 1: phase starting, served 0" in out and "awake (wake 1 served; read" in out


def test_a_wake_served_while_not_awake_is_not_done(world, capsys):
    """Its number served is done only while awake: served, then a later sleep under way, is no awake app (5.3)."""
    active(world, owner("asleep"), owner("closing", served=1, pending=1, cycle=sleeping(seq=2)))
    code, out, err = main(capsys, "wake")
    assert code == 2 and "awake (wake 1 served" not in out and "wake 1: phase closing, served 1" in out


def test_an_app_already_awake_acknowledges_a_wake_by_serving_it(world, capsys):
    active(world, owner("awake"), owner("awake", served=1, pending=1))
    assert main(capsys, "wake")[0] == 0


def test_make_wake_at_the_bound_is_pending_with_the_owners_phase(world, capsys):
    active(world, owner("asleep"))
    code, out, err = main(capsys, "wake")
    assert code == 2 and "PENDING after" in out and "wake 1 is not served yet (served 0)" in out


def test_make_wake_whose_number_cannot_be_read_says_so_and_is_pending(world, capsys):
    active(world, owner("asleep"), live_unreadable_after=1)
    code, out, err = main(capsys, "wake")
    assert code == 2 and "written; its number could not be read: make owner ARGS=--status" in out
    assert len(nudges(world)) == 1 and table(world)["intent#live"]["wake_pending"] == 1


# --- the watch's bound and its evidence ----------------------------------------------------

@pytest.fixture
def clocked(monkeypatch):
    """The watch in-process against readings of app (the script; the last repeats) and of intent#live as the CLI prints
    them, on a clock that only the readings and the waits move: (clock, reads, waits, run, script)."""
    clock, reads, waits, script = [0.0], [], [], []
    monkeypatch.setattr(cmd, "WATCH_SECONDS", 2.0)
    monkeypatch.setattr(cmd, "WATCH_EVERY", 1.0)

    def aws(*args):
        assert args[:2] == ("dynamodb", "get-item"), args
        pk = json.loads(args[args.index("--key") + 1])["pk"]["S"]
        reads.append((pk, clock[0]))
        if pk != "app":
            return 0, json.dumps({"Item": {"pk": {"S": pk}, "seq": {"N": "2"}}}), ""
        value = script.pop(0) if len(script) > 1 else script[0]
        value = value() if callable(value) else value
        item = {"pk": {"S": "app"}, "owner": {"S": json.dumps(value)}, "owner_version": {"N": "7"},
                "origin_journal": {"S": json.dumps({"active": {"epoch": EPOCH}})}, "origin_version": {"N": "3"}}
        return 0, json.dumps({"Item": item}), ""
    monkeypatch.setattr(cmd.guard, "aws", aws)

    def run(kind="sleep", n=None):
        return cmd.watch(kind, 1, n, 1000.0, clock=lambda: 1000.0 + clock[0], steady=lambda: clock[0],
                         wait=lambda seconds: (waits.append(seconds), clock.__setitem__(0, clock[0] + seconds)))
    return clock, reads, waits, run, script


def test_every_read_is_admitted_before_the_bound_and_no_wait_runs_past_it(clocked):
    clock, reads, waits, run, script = clocked
    script.append(owner("awake"))
    assert run() == 2
    assert reads == [("app", 0.0), ("intent#live", 0.0), ("app", 1.0), ("intent#live", 1.0)] and waits == [1.0]


def test_a_slow_read_that_reaches_the_bound_starts_no_further_read(clocked):
    """The latest intent is information only: it is not read once the bound has come."""
    clock, reads, waits, run, script = clocked

    def slow():
        clock[0] = 3.0
        return owner("awake")
    script.append(slow)
    assert run() == 2 and reads == [("app", 0.0)] and waits == []


def test_a_claim_given_up_since_is_history_at_the_bound(clocked, capsys):
    """Claimed, then the way back gave the sleep up (awake, no cycle): never said to be still carried out."""
    clock, reads, waits, run, script = clocked
    script.extend([owner("closing", cycle=sleeping()), owner("awake")])
    assert run() == 2
    out = capsys.readouterr().out
    assert "intent 1 is being carried out: phase closing" in out and "is being carried out at the last reading" not in out
    assert "intent 1 was observed claimed at" in out and "no cycle of it is under way and no outcome of it is recorded" in out
    assert "was not observed claimed" not in out


def test_a_claim_still_under_way_at_the_bound_is_said_as_present(clocked, capsys):
    clock, reads, waits, run, script = clocked
    script.append(owner("closing", cycle=sleeping()))
    assert run() == 2 and "intent 1 is being carried out at the last reading" in capsys.readouterr().out


def test_a_wake_served_while_not_awake_is_said_as_served_at_the_bound(clocked, capsys):
    """The watermark and the phase are two facts: served 1 during a later sleep is not "not served yet"."""
    clock, reads, waits, run, script = clocked
    script.append(owner("closing", served=1, pending=1, cycle=sleeping(seq=2)))
    assert run("wake", 1) == 2
    out = capsys.readouterr().out
    assert "not served yet" not in out and "wake 1 was served (served 1), but the app was not awake at the last reading (phase closing)" in out


@pytest.mark.parametrize("bad", [{"done": [entry("already asleep", seq=True)]}, {"done": [entry("sleep refused", seq=1.0)]},
                                 {"done": [entry("asleep", cycle={"kind": "sleep", "seq": True})]}, {"done": 7}, {"done": ["x"]},
                                 {"cycle": {"kind": "sleep", "seq": True}}, {"cycle": "sleep"}, {"phase": 3}])
def test_evidence_not_of_its_form_is_an_unreadable_observation(clocked, capsys, bad):
    """A boolean is no sequence, a done that is no list of mappings is no history: unreadable, never a completion and
    never a crash."""
    clock, reads, waits, run, script = clocked
    script.append(dict(owner("asleep"), **bad))
    assert run() == 2
    out = capsys.readouterr().out
    assert "the owner's state could not be read" in out and "acknowledged" not in out and "refused at" not in out


@pytest.mark.parametrize("wake", [{"served": True}, {"served": "1"}, [1], None])
def test_a_wake_not_of_its_form_is_unreadable_and_never_served(clocked, capsys, wake):
    clock, reads, waits, run, script = clocked
    script.append(dict(owner("awake"), wake=wake))
    assert run("wake", 1) == 2 and "the owner's state could not be read" in capsys.readouterr().out


@pytest.mark.parametrize("stored", [10 ** 400, 1e300, -1e300, "1000", True, None])
def test_an_unrenderable_time_is_said_and_a_valid_entry_still_ends_the_watch(clocked, capsys, stored):
    clock, reads, waits, run, script = clocked
    script.append(owner("asleep", done=[dict(entry("already asleep", seq=1), at=stored)]))
    assert run() == 0
    assert "intent 1 acknowledged: already asleep at an unreadable time" in capsys.readouterr().out


def test_no_read_begins_at_the_bound_itself(clocked, monkeypatch):
    clock, reads, waits, run, script = clocked
    monkeypatch.setattr(cmd, "WATCH_SECONDS", 0.0)
    script.append(owner("awake"))
    assert run() == 2 and reads == [] and waits == []
