"""REQ-594 step 6 part 4 (b): the lifecycle's owner (deploy/aws/lifecycle/owner.py), TC-REQ-594-79.

The module is loaded as it is. Its env is a world: the owner's store with its condition, what is wanted, an ECS
service with one task at most, an app whose gate keeps the real rule of backend/control.py (a process is named by task
and start id; a higher seq applies, the same repeats, a lower one is stale), the public readiness answer, and the
name's mover as a script of the results origin_mover.step gives. The cases are the failure traces of
the step 6 owner design, section 7 (2 and 10 belong to the adapter, b2).
"""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load():
    spec = importlib.util.spec_from_file_location("lifecycle_owner", ROOT / "deploy" / "aws" / "lifecycle" / "owner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


owner = load()
ARN = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/{:032x}"


class World:
    def __init__(self):
        self.clock, self.tasks_made = 1000.0, 1
        self.task = {"arn": ARN.format(1), "start": "s1", "address": "18.117.5.1", "definition": "testrobin:66"}
        self.desired, self.closed_at_start, self.restartable = 1, True, False
        self.app = {"closed": False, "seq": 1, "work": {"admission_held": False, "browser_reserved": False, "run_tasks": 0}}
        self.db_ready, self.ready_from = True, None
        self.name = ("live", "18.117.5.1")
        self.want = {"sleep": 0, "wake": 0, "back": 0}
        self.version = 5
        self.state = {"epoch": "e1", "phase": "awake", "task": self.task["arn"], "start": "s1", "definition": "testrobin:66", "address": "18.117.5.1",
                      "gate": {"admission": "open", "seq": 1}, "seq_floor": 1, "wake": {"pending": 0, "served": 0}, "sleep_seen": 0, "back_seen": 0,
                      "open": None, "cycle": None, "deadline": None, "done": []}
        self.save_mode, self.gate_mode, self.scale_mode, self.mover_script = [], [], [], []
        self.calls = []                                 # every external action, in order

    # the store
    def load(self):
        return self.version, copy.deepcopy(self.state)

    def save(self, version, state):
        mode = self.save_mode.pop(0) if self.save_mode else "ok"
        if mode == "conflict" or version != self.version:
            return "conflict"
        if mode == "unknown-lost":
            return "unknown"
        json.dumps(state)
        self.version, self.state = self.version + 1, copy.deepcopy(state)
        return "unknown" if mode == "unknown-kept" else "ok"

    def wanted(self):
        return dict(self.want)

    def now(self):
        return self.clock

    # ECS
    def service(self):
        t = self.task
        return {"task": t and t["arn"], "definition": t and t["definition"], "address": t and t["address"], "running": 1 if t else 0, "pending": 0,
                "desired": self.desired, "closed_at_start": self.closed_at_start, "restartable": self.restartable}

    def replace(self):
        """ECS replaces the task by itself: a new process, born as its definition says."""
        self.tasks_made += 1
        n = self.tasks_made
        self.task = {"arn": ARN.format(n), "start": f"s{n}", "address": f"18.117.5.{n}", "definition": "testrobin:66"}
        self.app = {"closed": self.closed_at_start, "seq": None, "work": dict.fromkeys(("admission_held", "browser_reserved"), False) | {"run_tasks": 0}}

    def scale(self, count):
        mode = self.scale_mode.pop(0) if self.scale_mode else "ok"
        if mode == "unsent":
            return "unsent", "the budget was over"
        self.calls.append(("scale", count))
        if mode == "refused":
            return "refused", "AccessDeniedException"
        if mode != "lost-not-applied":
            self.desired = count
            if count == 0 and mode != "slow":
                self.task = None
            elif self.task is None:
                self.replace()
        return ("accepted", "ok") if mode in ("ok", "slow") else ("unknown", "TimeoutExpired")

    # the app
    def gate(self, command):
        mode = self.gate_mode.pop(0) if self.gate_mode else "ok"
        self.calls.append(("gate", command["admission"], command["seq"]))
        if mode == "lost-before" or self.task is None:
            return "unanswered", "TimeoutExpired"
        view = lambda detail=None: {**({"detail": detail} if detail else {}), "admission": "closed" if self.app["closed"] else "open", "seq": self.app["seq"],  # noqa: E731
                                    "error": None, "task": self.task["arn"], "start": self.task["start"], "work": dict(self.app["work"]),
                                    "busy": any(bool(v) for v in self.app["work"].values())}
        if (command["task"], command["start"]) != (self.task["arn"], self.task["start"]):
            return "answered", 409, view("not this process")
        seq = self.app["seq"]
        if seq is not None and (command["seq"] < seq or (command["seq"] == seq and (command["admission"] == "closed") != self.app["closed"])):
            return "answered", 409, view("stale")
        if seq is None or command["seq"] > seq:
            self.app.update(closed=command["admission"] == "closed", seq=command["seq"])
        return ("unanswered", "TimeoutExpired") if mode == "lost-after" else ("answered", 200, view())

    def ready(self):
        if self.task is None or self.name != ("live", self.task["address"]):
            return "unanswered", "no route"
        who = self.ready_from or self.task
        return "answered", 200, {"ready": self.db_ready, "task": who["arn"], "start": who["start"]}

    # the name's mover, as a script of origin_mover.step's results; then done
    def mover(self, want, receipt):
        self.calls.append(("mover", tuple(want) if want else None, bool(receipt)))
        if receipt is not None:
            return {"state": "recorded", "text": "the receipt is in the journal"}
        if self.mover_script:
            got = self.mover_script.pop(0)
            return got if isinstance(got, dict) else {"state": got, "text": f"the mover said {got}"}
        self.name = tuple(want)
        return {"state": "done", "text": "confirmed"}


def run(world, limit=40):
    """Step as the caller does: again while it says so; the states seen."""
    seen = []
    for _ in range(limit):
        got = owner.step(world)
        seen.append(got["state"])
        if not got["again"]:
            return seen, got
    raise AssertionError(f"did not come to rest: {seen}")


def phase(world):
    return world.state["phase"]


def test_one_sleep_and_one_wake_in_the_contracts_order():
    w = World()
    w.want["sleep"] = 1
    run(w)
    assert phase(w) == "waiting" and w.app["closed"] and w.name == ("parked", None) and w.task is not None
    assert [c[0] for c in w.calls] == ["gate", "mover"] and w.state["deadline"] == 1120.0       # closed BEFORE parked; nothing stopped yet
    w.clock += 119
    assert run(w)[1]["state"] == "waiting" and ("scale", 0) not in w.calls
    w.clock += 2
    run(w)
    assert phase(w) == "asleep" and w.task is None and w.calls[-1] == ("scale", 0) and w.state["sleep_seen"] == 1 and w.state["task"] is None
    assert run(w)[1]["state"] == "idle" and run(w)[1]["state"] == "idle" and w.calls.count(("scale", 0)) == 1      # the sleep is consumed once
    w.want["wake"] = 7
    run(w)
    new = w.task
    assert phase(w) == "awake" and w.state["task"] == new["arn"] and w.state["start"] == new["start"] and w.name == ("live", new["address"])
    assert not w.app["closed"] and w.state["wake"] == {"pending": 7, "served": 7}
    after = w.calls[w.calls.index(("scale", 1)):]
    assert [c[0] for c in after] == ["scale", "mover", "gate"] and after[-1][1] == "open" and after[-1][2] > 1      # started, published, THEN opened
    assert run(w)[1]["state"] == "idle" and w.calls.count(("scale", 1)) == 1


def test_a_close_answered_busy_gives_the_sleep_up_once_and_opens_again():
    """Trace 4."""
    w = World()
    w.app["work"]["run_tasks"] = 1
    w.want["sleep"] = 3
    run(w)
    gates = [c for c in w.calls if c[0] == "gate"]
    assert phase(w) == "awake" and not w.app["closed"] and [g[1] for g in gates] == ["closed", "open"] and gates[1][2] > gates[0][2]
    assert w.state["sleep_seen"] == 3 and w.state["done"][-2]["what"] == "sleep refused" and not [c for c in w.calls if c[0] in ("mover", "scale")]
    w.app["work"]["run_tasks"] = 0
    assert run(w)[1]["state"] == "idle" and len([c for c in w.calls if c[0] == "gate"]) == 2       # the same intent does not run again
    w.want["sleep"] = 4
    run(w)
    assert phase(w) == "waiting"


@pytest.mark.parametrize("lost", ["lost-before", "lost-after"])
def test_a_lost_gate_answer_is_asked_again_with_the_same_command(lost):
    """Trace 5: a command is fixed when journalled; a retry repeats exactly it, also after other writes."""
    w = World()
    w.want["sleep"] = 1
    w.gate_mode = [lost, lost]
    seen, last = run(w)
    closes = [c for c in w.calls if c[0] == "gate"]
    assert last["state"] == "pending" and phase(w) == "closing" and not [c for c in w.calls if c[0] == "mover"]
    run(w), run(w)
    closes = [c for c in w.calls if c[0] == "gate"]
    assert len({c[2] for c in closes}) == 1 and len(closes) == 3 and phase(w) == "waiting"


def test_both_gate_answers_lost_and_a_late_close_after_the_reopen():
    """Trace 5: the close is confirmed busy, the reopen's answer is lost; the same higher command is repeated; a
    late copy of the close then meets the app's own fence."""
    w = World()
    w.app["work"]["admission_held"] = True
    w.want["sleep"] = 1
    w.gate_mode = ["ok", "lost-after", "lost-before"]
    run(w), run(w), run(w)
    gates = [c for c in w.calls if c[0] == "gate"]
    assert phase(w) == "awake" and [g[1] for g in gates] == ["closed", "open", "open", "open"] and len({g[2] for g in gates[1:]}) == 1
    assert w.state["done"][-1]["superseded"] == [gates[0][2]]
    late = w.gate({"task": w.task["arn"], "start": "s1", "admission": "closed", "seq": gates[0][2]})
    assert late[1] == 409 and late[2]["detail"] == "stale" and not w.app["closed"]


@pytest.mark.parametrize("at", ["closing", "parking", "waiting", "deadline"])
def test_a_task_replaced_before_the_stop_was_launched_is_brought_up_and_nothing_is_stopped(at):
    """Traces 6 and 10's rule (I4, I10): the old answers are void; the sleep is abandoned and consumed."""
    w = World()
    w.want["sleep"] = 1
    if at == "closing":
        owner.step(w)
        w.replace()
    elif at == "parking":
        w.mover_script = ["sent", "pending"]
        run(w)
        w.replace()
    else:
        run(w)
        w.clock += 121 if at == "deadline" else 5
        w.replace()
    run(w), run(w)
    assert phase(w) == "awake" and w.state["task"] == w.task["arn"] and w.state["start"] == w.task["start"] and ("scale", 0) not in w.calls
    assert w.name == ("live", w.task["address"]) and not w.app["closed"] and w.state["sleep_seen"] == 1
    assert [d["what"] for d in w.state["done"]][-2:] == ["abandoned", "awake"]


def test_an_unanswered_stop_is_settled_by_no_count_and_no_start_follows_it():
    """Trace 7: desired 0 and no task are read, the stop has no answer, a wake is pending: nothing is sent."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    w.scale_mode = ["lost-applied"]
    seen, last = run(w)
    assert last["state"] == "unresolved" and phase(w) in ("stopping", "unresolved") and w.task is None and w.desired == 0
    w.want["wake"] = 2
    for _ in range(4):
        seen, last = run(w)
    assert last["state"] == "unresolved" and phase(w) == "unresolved" and ("scale", 1) not in w.calls and w.calls.count(("scale", 0)) == 1
    assert w.state["wake"]["pending"] == 2 and w.state["wake"]["served"] == 0 and w.state["open"]["outcome"] == "unknown"       # the wake is kept
    w.want["back"] = 1
    assert run(w)[1]["state"] == "unresolved" and ("scale", 1) not in w.calls           # the way back is blocked by the same operation


def test_a_stop_journalled_without_its_receipt_reads_as_maybe_sent():
    """Trace 3 for the task count: the answer came and could not be written."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    w.save_mode = ["ok", "unknown-lost", "unknown-lost"]
    got = owner.step(w)
    assert got["state"] == "receipt-unsaved" and w.state["open"]["outcome"] == "dispatching" and w.calls.count(("scale", 0)) == 1
    seen, last = run(w)
    assert last["state"] == "unresolved" and "has no receipt: it may have been sent" in w.state["why"] and w.calls.count(("scale", 0)) == 1


@pytest.mark.parametrize("mode, state, text", [("refused", "halted", "refused the task count 0"), ("unsent", "waiting", None)])
def test_a_refused_stop_halts_and_one_that_was_never_launched_changes_nothing(mode, state, text):
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    w.scale_mode = [mode]
    owner.step(w)
    assert phase(w) == state and w.state["open"] is None and w.task is not None and (text is None or text in w.state["why"])


def test_a_wake_during_a_sleep_is_served_after_it_and_one_written_before_a_sleep_survives_it():
    """Trace 8, both halves."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.want["wake"] = 1                                   # a visitor, while the name is parked
    w.clock += 121
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 0)) == 1 and w.calls.count(("scale", 1)) == 1 and w.state["wake"] == {"pending": 1, "served": 1}
    assert w.calls.index(("scale", 0)) < w.calls.index(("scale", 1))        # the sleep was finished first, and never erased the wake
    w2 = World()
    w2.want.update(wake=4, sleep=1)                      # the wake was written first; the owner reads both at once
    run(w2)
    w2.clock += 121
    run(w2)
    assert phase(w2) == "awake" and w2.calls.count(("scale", 1)) == 1 and w2.state["wake"] == {"pending": 4, "served": 4}


def test_ready_counts_only_from_the_bound_task_with_its_start_id():
    """Trace 9."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    run(w)
    w.want["wake"] = 1
    w.ready_from = {"arn": ARN.format(99), "start": "s99"}       # another process answers through the public name
    seen, last = run(w)
    assert phase(w) == "proving" and last["state"] == "pending" and not [c for c in w.calls if c[0] == "gate" and c[1] == "open"]
    w.ready_from, w.db_ready = None, False
    assert run(w)[1]["state"] == "pending" and phase(w) == "proving"
    w.db_ready = True
    run(w)
    assert phase(w) == "awake" and w.state["start"] == w.task["start"]


def test_a_replacement_while_awake_is_proved_and_opened_and_an_unacceptable_one_stays_closed():
    """Trace 11 (I4, I5)."""
    w = World()
    w.replace()
    run(w)
    assert phase(w) == "awake" and w.state["task"] == w.task["arn"] and not w.app["closed"] and w.name == ("live", w.task["address"])
    w.closed_at_start = False                            # a definition that would open at start
    w.replace()
    w.app["closed"] = True
    before = len(w.calls)
    seen, last = run(w)
    assert phase(w) == "halted" and "does not start with admission closed" in w.state["why"] and w.app["closed"]
    assert w.calls[before:] == []                        # no gate command, no name change, no count: it stays as it is
    w.closed_at_start, w.restartable = True, True
    w.want["back"] = 1
    assert run(w)[1]["state"] == "halted" and w.app["closed"]


@pytest.mark.parametrize("mode, expected", [("unknown-lost", "store-unknown"), ("unknown-kept", "store-unknown"), ("conflict", "conflict")])
def test_no_external_action_follows_a_write_that_was_not_confirmed(mode, expected):
    """Traces 1 and 12 (I1, I3): a lost condition is a reload; an unanswered write authorises nothing."""
    w = World()
    w.want["sleep"] = 1
    w.save_mode = [mode]
    got = owner.step(w)
    assert got["state"] == expected and w.calls == []
    w2 = World()
    w2.want["sleep"] = 1
    run(w2)
    w2.clock += 121
    w2.save_mode = [mode]
    got = owner.step(w2)
    assert got["state"] == expected and ("scale", 0) not in w2.calls


@pytest.mark.parametrize("said, ends, sends_again", [("refused", "halted", False), ("unresolved", "unresolved", False), ("drift", "unresolved", False),
                                                   ("stopped", "unresolved", False), ("conflict", "waiting", False), ("store-unknown", "parking", True)])      # a conflict is read again at once
def test_the_movers_results_are_mapped_one_by_one(said, ends, sends_again):
    w = World()
    w.want["sleep"] = 1
    w.mover_script = ["prepared", "marked", "sent", "pending", "retry", "never-sent", said]
    for _ in range(12):
        run(w)
        if phase(w) != "parking" or not w.mover_script:
            break
    assert phase(w) == ends and (w.name == ("live", "18.117.5.1") or ends == "waiting") and ("scale", 0) not in w.calls
    if sends_again:
        run(w)
        assert phase(w) == "waiting"


def test_a_receipt_the_mover_could_not_write_is_kept_and_handed_in_before_anything_else():
    """Trace 3 for the name (I3)."""
    w = World()
    w.want["sleep"] = 1
    receipt = {"claim": "c" * 32, "outcome": "accepted", "detail": "/change/C0009"}
    w.mover_script = [{"state": "receipt-unsaved", "text": "could not be written", "receipt": receipt}]
    seen, last = run(w)
    assert last["state"] == "receipt-unsaved" and last["receipt"] == receipt and w.state["open"] == {"kind": "name", "target": ["parked", None], "receipt": receipt}
    run(w)
    handed = [c for c in w.calls if c[0] == "mover"]
    assert handed[1] == ("mover", None, True) and phase(w) == "waiting"      # handed in first; then the parking went on
    w2 = World()                                         # and when the owner could not keep it either, the caller hands it in
    w2.want["sleep"] = 1
    w2.mover_script = [{"state": "receipt-unsaved", "text": "could not be written", "receipt": receipt}]
    owner.step(w2), owner.step(w2)                       # the close journalled, then confirmed: parking
    assert phase(w2) == "parking"
    w2.save_mode = ["unknown-lost"]
    got = owner.step(w2)
    assert got["state"] == "receipt-unsaved" and w2.state["open"] is None
    assert owner.step(w2, receipt=got["receipt"])["state"] == "progress" and w2.calls[-1] == ("mover", None, True)


def test_the_way_back_goes_through_this_owner_and_not_through_the_name():
    """I9: unresolved by the name; the edge is back at the load balancer; the back intent proves and opens."""
    w = World()
    w.want["sleep"] = 1
    w.mover_script = ["unresolved"]
    run(w)
    assert phase(w) == "unresolved" and w.app["closed"]
    assert run(w)[1]["state"] == "unresolved"
    w.want["back"] = 1
    movers = len([c for c in w.calls if c[0] == "mover"])
    run(w)
    assert phase(w) == "awake" and not w.app["closed"] and len([c for c in w.calls if c[0] == "mover"]) == movers and w.state["back_seen"] == 1
    w.want["sleep"] = 2                                   # from asleep the way back starts the task and does not publish
    w.mover_script = []
    run(w)
    w.clock += 121
    run(w)
    w.name = ("live", "0.0.0.0")
    w.want["back"] = 2
    movers = len([c for c in w.calls if c[0] == "mover"])
    owner.step(w), owner.step(w)
    w.name = ("live", w.task["address"])                 # reachable (through the load balancer, in the real world)
    run(w)
    assert phase(w) == "awake" and len([c for c in w.calls if c[0] == "mover"]) == movers


@pytest.mark.parametrize("bend", [lambda b: b["work"].update(run_tasks=True), lambda b: b["work"].update(admission_held=0), lambda b: b["work"].pop("browser_reserved"),
                                  lambda b: b["work"].update(extra=0), lambda b: b.update(busy=None), lambda b: b.update(busy=True), lambda b: b.update(seq=b["seq"] + 1),
                                  lambda b: b.update(start="other"), lambda b: b.update(admission="open"), lambda b: b["work"].update(run_tasks=-1),
                                  lambda b: (b["work"].update(run_tasks=True), b.update(busy=True))])       # a boolean is no count, also when "busy" agrees with it
def test_only_an_exact_answer_of_the_exact_process_proves_idle(bend):
    command = {"task": "t", "start": "s", "admission": "closed", "seq": 9}
    body = {"task": "t", "start": "s", "admission": "closed", "seq": 9, "busy": False, "work": {"admission_held": False, "browser_reserved": False, "run_tasks": 0}}
    assert owner.gate_proof(copy.deepcopy(body), command) is False
    bent = copy.deepcopy(body)
    bend(bent)
    assert owner.gate_proof(bent, command) is None and owner.gate_proof("closed", command) is None


def test_not_activated_and_an_unknown_phase_do_nothing():
    w = World()
    w.state = None
    assert owner.step(w)["state"] == "inactive" and w.calls == []
    w.state = {"phase": "dreaming"}
    assert owner.step(w)["state"] == "stopped" and w.calls == []
    text = (ROOT / "deploy" / "aws" / "lifecycle" / "owner.py").read_text()
    assert "import " not in text.split('"""', 2)[2]      # no I/O of its own: it imports nothing


def test_an_accepted_stop_is_not_asleep_until_no_task_runs():
    """I3: acceptance is not completion."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    w.scale_mode = ["slow"]                              # accepted; the task takes its time to stop
    run(w)
    assert phase(w) == "stopping" and w.state["open"]["outcome"] == "accepted" and w.task is not None
    assert run(w)[1]["state"] == "pending" and phase(w) == "stopping" and w.state["task"] is not None
    w.task = None
    run(w)
    assert phase(w) == "asleep" and w.calls.count(("scale", 0)) == 1


def test_a_gate_command_is_numbered_above_every_number_this_owner_has_used():
    w = World()
    w.state["seq_floor"], w.app["seq"] = 50, 50          # an earlier life of the owner numbered up to 50 on this process
    w.want["sleep"] = 1
    run(w)
    (closed,) = [c for c in w.calls if c[0] == "gate"]
    assert closed[2] > 50 and phase(w) == "waiting" and w.app["closed"]


def test_a_wake_asked_while_awake_is_served_by_that_and_starts_nothing():
    w = World()
    w.want["wake"] = 3
    run(w)
    assert phase(w) == "awake" and w.state["wake"] == {"pending": 3, "served": 3} and w.calls == []
    assert run(w)[1]["state"] == "idle"


def test_a_started_task_whose_definition_would_open_at_start_is_not_adopted():
    """I5 at the wake: the definition is judged whenever a task is adopted, not once."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    run(w)
    w.closed_at_start = False
    w.want["wake"] = 1
    run(w)
    assert phase(w) == "halted" and "does not start with admission closed" in w.state["why"]
    assert not [c for c in w.calls if c == ("mover", ("live", w.task["address"]), False)] and not [c for c in w.calls if c[0] == "gate" and c[1] == "open"]
