"""REQ-594 step 6 part 4 (b), b2.1c: the function that runs the owner (deploy/aws/lifecycle/owner_function.py),
TC-REQ-594-82. The adapter's contract, sections 5 and 6 (the step 6 adapter design, v .6).

The loop runs the REAL owner, the REAL mover, owner_store and owner_world on the cycle suite's stand-in for AWS and
the app, here with a clock: a started task runs after START seconds, a change of the name reads INSYNC after SYNC
seconds, a task that is being stopped is stopped after STOP seconds. Time passes only where the function waits.
"""
import importlib.util
import json
import sys
import threading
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


class Rig:
    """One container: the function on a timed cloud. invoke() is one invocation with its own budget of seconds."""

    def __init__(self, cloud=None):
        self.cloud = cloud or Timed()
        self.world = wmod.World(self.cloud.clients(), wmod.config(base.ENVIRON), owner, mover, store, remaining=lambda: 0.0, reserve=0.0,
                                open_=self.cloud.open, clock=lambda: self.cloud.clock)
        self.lines, self.naps, self.exits = [], 0, []
        self.function = fmod.Function(self.world, owner, wmod, log=self.lines.append, sleep=self.nap, exit=self.exits.append)      # the process's end is recorded, not made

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
    copies = [json.loads(line) for line in rig.lines if "owner_receipt" in line]
    assert len(copies) == 1 and copies[0]["owner_receipt"]["outcome"] == "accepted" and copies[0]["id"] == copies[0]["owner_receipt"]["op"]
    assert (copies[0]["epoch"], copies[0]["request"], copies[0]["hand_in"]) == ("e1", "req-7", fmod.HAND_IN)
    assert answer["phase"] == "awake" and "receipts" not in answer and rig.function.receipts == [] and rig.cloud.counts == [0, 1]


def test_a_receipt_that_is_still_refused_is_answered_whole_and_handed_in_first_by_the_next_invocation():
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    refuse_the_receipt(rig, 10_000)
    answer = rig.invoke()
    held = answer["receipts"]
    assert len(held) == 1 and held[0]["outcome"] == "accepted" and answer["state"] == "receipt-unsaved" and "time is used up" in answer["ended"]
    assert sum("owner_receipt" in line for line in rig.lines) == 1 and rig.cloud.counts == [0, 1]       # logged once, sent once
    rig.cloud.table.mode = []
    after = rig.invoke()                             # the same container: it still holds the receipt
    assert after["phase"] == "awake" and "receipts" not in after and rig.cloud.counts == [0, 1]
    assert sum("owner_receipt" in line for line in rig.lines) == 1


def test_a_new_container_knows_nothing_and_the_operator_hands_the_logged_receipt_in_with_the_event():
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    refuse_the_receipt(rig, 10_000)
    logged = rig.invoke()["receipts"][0]
    rig.cloud.table.mode = []
    fresh = Rig(rig.cloud)                           # another container on the same account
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


def test_a_log_line_that_cannot_be_written_fails_the_invocation_with_the_whole_receipt_and_claims_nothing():
    rig = Rig().asleep()
    rig.cloud.intent["wake_pending"] = 1
    refuse_the_receipt(rig, 10_000)

    def broken(line):
        raise OSError("the log is gone")
    rig.function.log = broken
    with pytest.raises(RuntimeError) as failed:
        rig.invoke()
    said = str(failed.value)
    receipt = rig.function.receipts[0]
    assert json.dumps(receipt, sort_keys=True) in said and "COULD NOT BE WRITTEN" in said and "NOT IN THE STATE ITEM" in said and fmod.HAND_IN in said
    assert rig.function.logged == [] and [owed for owed, _ in rig.function.owed] == [receipt] and rig.cloud.counts == [0, 1]
    reads = rig.cloud.table.reads
    with pytest.raises(RuntimeError, match="COULD NOT BE WRITTEN"):       # the next invocation: the copy first, and while it fails nothing is handed in
        rig.invoke()
    assert rig.cloud.table.reads == reads
    rig.function.log, rig.cloud.table.mode, before = rig.lines.append, [], len(rig.lines)
    assert rig.invoke()["phase"] == "awake" and "owner_receipt" in rig.lines[before] and sum("owner_receipt" in line for line in rig.lines) == 1      # written first, then handed in
    assert rig.function.receipts == [] and rig.function.logged == [] and rig.function.owed == []


def test_no_step_is_begun_while_a_change_left_behind_has_not_returned(monkeypatch):
    rig, release = Rig(), threading.Event()
    monkeypatch.setattr(fmod, "SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(fmod, "LAST_SECONDS", 0.05)
    thread = threading.Thread(target=release.wait, args=(5,), daemon=True)
    thread.start()
    rig.world.behind.append(wmod.Left(thread, {}, None))      # as the world keeps a call it went on without (since #600)
    reads = rig.cloud.table.reads
    answer = rig.invoke()
    assert answer["steps"] == 0 and "has not returned" in answer["ended"] and rig.cloud.table.reads == reads
    # v .7: the worker still lives when the stepping has ended: the answer line, then the line of the end, then the process is ended
    assert rig.exits == [1] and json.loads(rig.lines[-2])["owner"] == answer and "the process is ended" in json.loads(rig.lines[-1])["owner"]
    release.set()
    thread.join(2)
    assert rig.invoke()["steps"] == 1 and rig.exits == [1]      # it has returned: a normal return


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


def test_the_lambda_entry_builds_each_client_with_one_attempt_once_per_container(monkeypatch):
    cloud, made = Timed(), []
    boto3 = types.SimpleNamespace(client=lambda name, config: made.append((name, config)) or cloud)
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.syspath_prepend(str(LIFE))
    for name in ("owner", "origin_mover", "owner_store", "owner_world"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    for name, value in base.ENVIRON.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(fmod, "_FUNCTION", None)
    monkeypatch.setattr("builtins.print", lambda *args, **more: None)
    context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: 300_000, aws_request_id="req-1")
    cloud.open = None                                # at rest the app is not asked; the world's own opener is never used here
    first = fmod.handler({}, context)
    assert first["phase"] == "awake" and first["steps"] == 1 and sorted(name for name, _ in made) == ["dynamodb", "ec2", "ecs", "route53", "ssm"]
    assert all(config.retries == {"total_max_attempts": 1} and (config.connect_timeout, config.read_timeout) == (fmod.CONNECT_SECONDS, fmod.SOCKET_SECONDS) for _, config in made)
    fmod.handler({"nudge": 1}, context)
    assert len(made) == 5                            # the second invocation of the container builds nothing
