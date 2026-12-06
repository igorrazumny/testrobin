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
                      "open": None, "cycle": None, "deadline": None, "done": [],
                      # part 5 (4b, v .17): a sleep is taken only under route direct, so the world starts committed to it
                      "route": "direct", "route_gen": 0, "prepared": {"epoch": "e1", "gen": 0, "seq": 1, "task": self.task["arn"], "start": "s1",
                                                                       "definition": "testrobin:66", "address": "18.117.5.1", "name": {"revision": 8, "claim": "c0", "id": "n0"}}}
        self.save_mode, self.gate_mode, self.scale_mode, self.mover_script = [], [], [], []
        self.calls = []                                 # every external action, in order
        self.stopped, self.ids, self.service_fails = [], 0, 0
        self.ghost, self.alb, self.mover_takes, self.pending, self.selected = None, False, 0.0, 0, "testrobin:66"      # an old process that still answers; the edge back at the load balancer
        self.name_rev, self.journal_version = 8, 20     # what the name's done rests on, as the mover gives it
        self.others, self.unadoptable = [], None         # running tasks beside the one, by ARN (then there is no single task); the adapter's reason against a definition
        self.crowd_stops, self.crowd_made = True, 0     # a task of the crowd that goes reads as STOPPED; False: ECS does not show it as stopped (yet)
        self.lagging, self.draining = [], 0             # tasks that are listed while no count shows them yet; tasks that still run and are no longer listed

    @property
    def crowd(self):
        return len(self.others)

    @crowd.setter
    def crowd(self, count):
        """`count` running tasks beside the one, each with an ARN of its own that is never used again (ECS never uses
        one twice); those that go read as STOPPED, or are just gone."""
        gone, self.others = self.others[count:], self.others[:count]
        while len(self.others) < count:
            self.crowd_made += 1
            self.others.append(ARN.format(900 + self.crowd_made))
        if self.crowd_stops:
            self.stopped += [arn for arn in gone if arn not in self.stopped]

    # the store
    def load(self):
        return self.version, copy.deepcopy(self.state)

    def save(self, version, state):
        mode = self.save_mode.pop(0) if self.save_mode else "ok"
        if mode == "raise":
            raise owner.Unreadable("the table did not answer")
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

    def new_id(self):
        self.ids += 1
        return f"op{self.ids}"

    # ECS
    def service(self):
        if self.service_fails:
            self.service_fails -= 1
            raise owner.Unreadable("ECS did not answer")
        t = None if self.crowd or self.lagging else self.task      # as the adapter gives it: a task only when it is the one task listed, and runs
        return {"task": t and t["arn"], "definition": t and t["definition"], "address": t and t["address"], "running": (1 if self.task else 0) + self.crowd + self.draining,
                "listed": ([self.task["arn"]] if self.task else []) + list(self.others) + list(self.lagging),
                "pending": self.pending, "desired": self.desired, "selected": self.selected, "closed_at_start": self.closed_at_start,
                "restartable": self.restartable, "unadoptable": self.unadoptable, "stopped": list(self.stopped)}

    def stop_task(self):
        """ECS has stopped the task: it reads as STOPPED and nothing runs."""
        if self.task:
            self.stopped.append(self.task["arn"])
        self.task = None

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
                self.stop_task()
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
        if self.ghost and (command["task"], command["start"]) == (self.ghost["arn"], self.ghost["start"]):      # the old process, over an old route
            return "answered", 200, {"admission": command["admission"], "seq": command["seq"], "error": None, "task": command["task"], "start": command["start"],
                                     "work": dict(self.app["work"]), "busy": False}
        if (command["task"], command["start"]) != (self.task["arn"], self.task["start"]):
            return "answered", 409, view("not this process")
        seq = self.app["seq"]
        if seq is not None and (command["seq"] < seq or (command["seq"] == seq and (command["admission"] == "closed") != self.app["closed"])):
            return "answered", 409, view("stale")
        if seq is None or command["seq"] > seq:
            self.app.update(closed=command["admission"] == "closed", seq=command["seq"])
        return ("unanswered", "TimeoutExpired") if mode == "lost-after" else ("answered", 200, view())

    def ready(self):
        if self.task is None or (not self.alb and self.name != ("live", self.task["address"])):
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
        if tuple(want) != self.name:                     # a change: a new revision, and the journal one version further
            self.name_rev, self.journal_version = self.name_rev + 1, self.journal_version + 1
        self.name = tuple(want)
        self.clock += self.mover_takes                   # the confirming call itself takes time
        return {"state": "done", "text": "confirmed", "evidence": self.evidence(want)}

    def evidence(self, want):
        return {"target": list(want), "revision": self.name_rev, "claim": f"{self.name_rev:032x}", "id": f"/change/C{self.name_rev:04d}",
                "confirmed": "insync", "version": self.journal_version}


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


def bare(goal):
    """A goal without the time it was first set (which has its own case)."""
    return {k: v for k, v in (goal or {}).items() if k != "since"}


def leave(w, seq):
    """The edge tool's leave L of the owner's current generation (4b, v .17, rule 4)."""
    w.want["route"] = {"kind": "leave", "seq": seq, "epoch": "e1", "gen": w.state.get("route_gen", 0), "old": False}


def back(w, seq):
    """The edge tool's back B for the completed leave whose witness is current (rule 5)."""
    left = w.state["left"]
    w.want["route"] = {"kind": "back", "seq": seq, "epoch": "e1", "gen": w.state["route_gen"], "leave": left["seq"], "old": False}


def return_to_alb(w, l_seq, b_seq):
    """The whole way back of v .17: a leave latched and completed (its witness), then a back and its back_done."""
    leave(w, l_seq)
    run(w)
    assert w.state["route"] == "leaving" and (w.state["left"] or {}).get("seq") == l_seq, (phase(w), w.state.get("why"))
    w.alb = True                                         # the edge tool moves the edge back to the load balancer
    back(w, b_seq)
    run(w)
    assert w.state["route"] == "alb" and (w.state["back_done"] or {}).get("seq") == b_seq, (phase(w), w.state.get("why"))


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
    assert [d["what"] for d in w.state["done"]][-3:] == ["abandoned", "prepared", "awake"]       # rule 6 under direct: the token rebuilt
    assert w.state["route"] == "direct" and w.state["prepared"]["task"] == w.task["arn"] and w.state["route_work"] is None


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
    leave(w, 1)                                          # v .17: a leave latches over the unknown stop, and the stop's barrier holds
    assert run(w)[1]["state"] == "unresolved" and ("scale", 1) not in w.calls and w.state["route"] == "leaving" and w.state["left"] is None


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


def test_the_movers_refusal_halts_and_nothing_else_of_it_ends_the_parking():
    """The mover's table (I3), and unresolved, drift and stopped are looked at again."""
    w = World()
    w.want["sleep"] = 1
    w.mover_script = ["refused"]
    run(w)
    assert phase(w) == "halted" and "refused" in w.state["why"] and ("scale", 0) not in w.calls
    for said in ("unresolved", "drift", "stopped", "store-unknown", "pending", "retry", "conflict", "prepared", "never-sent"):
        w = World()
        w.want["sleep"] = 1
        w.mover_script = [said, said]
        seen, last = run(w)
        asked = len([c for c in w.calls if c[0] == "mover"])
        assert phase(w) in ("parking", "waiting") and w.state["open"] is None, said
        for _ in range(3):
            run(w)
        assert phase(w) == "waiting" and len([c for c in w.calls if c[0] == "mover"]) > asked or said in ("conflict", "prepared", "never-sent"), said
        assert phase(w) == "waiting" and ("scale", 0) not in w.calls, said
    w = World()
    w.want["sleep"] = 1
    w.mover_script = ["a state nobody knows"]
    assert run(w)[1]["state"] == "stopped" and phase(w) == "parking"


def real_mover_world():
    """The owner on the REAL origin_mover (the insync rule), over the mover suite's own Route 53 world."""
    spec = importlib.util.spec_from_file_location("mover_suite", ROOT / "backend" / "tests" / "test_req594_origin_mover.py")
    suite = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(suite)
    w, m = World(), suite.World()
    w.task["address"], w.state["address"] = suite.IP, suite.IP
    for _ in range(4):
        assert suite.mover.step(m, ("live", suite.IP), proof="insync")["state"] in ("prepared", "marked", "sent", "done")
    w.mover = lambda want, receipt: (w.calls.append(("mover", tuple(want) if want else None, bool(receipt))), suite.mover.step(m, want, receipt, proof="insync"))[1]
    return w, m, suite


def test_with_the_real_mover_a_journal_that_cannot_be_read_once_does_not_end_the_reconciliation():
    """The park is accepted, the journal's read fails once, then the change reads INSYNC."""
    w, m, suite = real_mover_world()
    w.want["sleep"] = 1
    owner.step(w), owner.step(w)                         # closing journalled, confirmed: parking
    m.status = "PENDING"
    seen, last = run(w)
    assert phase(w) == "parking" and len(m.sent) == 2 and m.journal["open"]["outcome"] == "accepted"
    real_load, fails = m.load, [1]

    def failing():
        if fails[0]:
            fails[0] -= 1
            raise suite.mover.Unreadable("the table did not answer")
        return real_load()
    m.load = failing
    seen, last = run(w)
    assert last["state"] == "pending" and phase(w) == "parking" and "stopped" in last["text"]
    m.status = "INSYNC"
    run(w)
    assert phase(w) == "waiting" and len(m.sent) == 2 and m.journal["open"] is None and m.journal["published"]["mode"] == "parked"


def test_with_the_real_mover_an_unanswered_change_stays_open_and_is_never_sent_again():
    w, m, suite = real_mover_world()
    w.want["sleep"] = 1
    m.send_mode = "lost-applied"
    for _ in range(6):
        seen, last = run(w)
    assert phase(w) == "parking" and last["state"] == "unresolved" and len(m.sent) == 2 and ("scale", 0) not in w.calls


def test_a_receipt_the_mover_could_not_write_is_kept_and_handed_in_before_anything_else():
    """Trace 3 for the name (I3)."""
    w = World()
    w.want["sleep"] = 1
    receipt = {"claim": "c" * 32, "outcome": "accepted", "detail": "/change/C0009"}
    w.mover_script = [{"state": "receipt-unsaved", "text": "could not be written", "receipt": receipt}]
    seen, last = run(w)
    assert last["state"] == "receipt-unsaved" and last["receipt"] == receipt and w.state["held"] == receipt and phase(w) == "parking"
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
    assert got["state"] == "receipt-unsaved" and not w2.state.get("held")
    assert owner.step(w2, receipt=got["receipt"])["state"] == "recorded" and w2.calls[-1] == ("mover", None, True)
    w3 = World()                                         # a receipt comes with ANOTHER label too (never-sent), and is held all the same
    w3.want["sleep"] = 1
    w3.mover_script = [{"state": "never-sent", "text": "its closing is not settled", "receipt": receipt}]
    seen, last = run(w3)
    assert last["state"] == "receipt-unsaved" and last["receipt"] == receipt and w3.state["held"] == receipt
    looks = []

    def unread(want, given):                             # the mover could not read the journal: its answer says nothing about that claim
        looks.append((want, bool(given)))
        return {"state": "stopped", "text": "the journal could not be read"}
    w3.mover = unread
    again = owner.step(w3)
    assert again["state"] == "receipt-unsaved" and again["receipt"] == receipt and w3.state["held"] == receipt and looks == [(None, True)]      # no evidence: it is kept
    seen = {"where": "open", "outcome": "accepted", "id": "/change/C0001"}      # the journal was read: it holds another answer for that claim
    w3.mover = lambda want, given: {"state": "stopped", "text": "names no open change that it could settle", "journal": seen}
    let_go = owner.step(w3)                              # let go by the paired write, as stale, and given to the caller for its record (v .12)
    assert let_go["state"] == "stale" and let_go["released"] == receipt and "receipt" not in let_go and not w3.state.get("held")
    assert "the journal holds accepted for that claim" in let_go["text"]


def test_the_way_back_goes_through_this_owner_and_not_through_the_name():
    """I9: the name's change is unresolved; the edge is back at the load balancer; the back intent proves and opens."""
    w = World()
    w.want["sleep"] = 1
    w.mover_script = ["unresolved"] * 50
    run(w)
    assert phase(w) == "parking" and w.app["closed"] and run(w)[1]["state"] == "unresolved"
    leave(w, 1)                                           # v .17: a leave latches over the unresolved change of the name
    run(w)
    assert w.state["route"] == "leaving" and w.state["goal"]["kind"] == "leave" and w.state["left"] is None       # its witness needs the name: it waits for it
    w.mover_script = []                                   # the name's change is reconciled; the leave's way up publishes, proves, opens
    run(w)
    assert phase(w) == "awake" and not w.app["closed"] and w.state["left"]["seq"] == 1 and w.state["sleep_seen"] == 1
    w.alb = True
    back(w, 1)
    movers = len([c for c in w.calls if c[0] == "mover"])
    run(w)
    assert phase(w) == "awake" and len([c for c in w.calls if c[0] == "mover"]) == movers and w.state["back_seen"] == 1   # the way back never touches the name
    assert run(w)[1]["state"] == "idle" and w.state["route"] == "alb" and w.state["goal"] is None and w.state["back_done"]["seq"] == 1
    w.want["sleep"] = 2                                   # under route alb a sleep is refused (rule 1): the edge does not use the name
    run(w)
    assert phase(w) == "awake" and w.state["sleep_seen"] == 2 and w.state["done"][-1]["what"] == "sleep refused" and len([c for c in w.calls if c[0] == "gate" and c[1] == "closed"]) == 1
    w = World()                                          # from asleep the leave starts the task; after the back nothing publishes
    w.want["sleep"] = 2
    run(w)
    w.clock += 121
    run(w)
    assert phase(w) == "asleep"
    return_to_alb(w, 2, 2)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 1


def test_a_back_intent_comes_before_the_stop_and_the_sleep_it_abandons_is_consumed():
    """A leave latched in `waiting` comes before
    the stop (no stop is sent after it), its way up abandons and consumes the sleep, and the back follows its witness."""
    w = World()
    w.want["sleep"] = 7
    run(w)
    assert phase(w) == "waiting"
    leave(w, 9)
    w.clock += 121                                       # the deadline passes with the leave there
    run(w)
    assert phase(w) == "awake" and ("scale", 0) not in w.calls and not w.app["closed"] and w.state["sleep_seen"] == 7
    assert w.state["route"] == "leaving" and w.state["left"]["seq"] == 9
    w.alb = True
    back(w, 3)
    run(w)
    assert w.state["route"] == "alb" and w.state["back_done"]["seq"] == 3 and phase(w) == "awake"
    for _ in range(3):
        assert run(w)[1]["state"] == "idle"
    assert len([c for c in w.calls if c[0] == "gate" and c[1] == "closed"]) == 1 and phase(w) == "awake"
    w.want["sleep"] = 8                                   # a later sleep is a new intent, and is refused under route alb (rule 1)
    run(w)
    assert phase(w) == "awake" and w.state["sleep_seen"] == 8 and len([c for c in w.calls if c[0] == "gate" and c[1] == "closed"]) == 1


@pytest.mark.parametrize("at", ["closing", "opening"])
def test_no_gate_command_is_sent_without_a_fresh_reading_of_the_service(at):
    """The gate's effects had bypassed the service check."""
    w = World()
    if at == "closing":
        w.want["sleep"] = 1
        owner.step(w)
    else:
        w.replace()
        for _ in range(3):
            owner.step(w)
    assert phase(w) == at
    gates = len([c for c in w.calls if c[0] == "gate"])
    w.service_fails = 2
    assert owner.step(w)["state"] == "stopped" and owner.step(w)["state"] == "stopped" and len([c for c in w.calls if c[0] == "gate"]) == gates
    run(w)
    assert len([c for c in w.calls if c[0] == "gate"]) == gates + 1


def test_an_old_process_that_still_answers_is_not_recorded_as_awake():
    """The task is replaced before the open is sent; the old process answers its own command."""
    w = World()
    w.replace()
    for _ in range(3):
        owner.step(w)
    assert phase(w) == "opening"
    w.ghost = dict(w.task)
    w.replace()                                          # and the service now selects another task, closed
    run(w), run(w)
    assert phase(w) == "awake" and w.state["task"] == w.task["arn"] and w.state["start"] == w.task["start"] and not w.app["closed"]
    assert w.state["task"] != w.ghost["arn"]


def test_the_bound_task_is_its_arn_its_definition_and_its_address():
    w = World()
    w.task["address"] = "18.117.5.77"                     # the same ARN at another address is not the bound task
    run(w)
    assert phase(w) == "awake" and w.state["address"] == "18.117.5.77" and "abandoned" in [d["what"] for d in w.state["done"]][-3:]
    # v .19: a changed binding is a replacement for the route too: under direct the token is rebuilt for the new address
    assert w.state["route"] == "direct" and w.state["prepared"]["address"] == "18.117.5.77" and w.name == ("live", "18.117.5.77")


@pytest.mark.parametrize("answer, saves, ends", [("ok", ["ok", "unknown-lost", "unknown-lost"], "asleep"), ("ok", ["ok", "raise", "raise"], "asleep"),
                                                ("refused", ["ok", "unknown-lost", "unknown-lost"], "halted"), ("refused", ["ok", "raise", "raise"], "halted"),
                                                ("unsent", ["ok", "unknown-lost", "unknown-lost"], "waiting"), ("unsent", ["ok", "raise", "raise"], "waiting")])
def test_what_the_service_answered_is_never_lost_with_the_write_that_should_have_kept_it(answer, saves, ends):
    """The receipt is handed to the caller, and handed in by the operation's id."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    w.scale_mode, w.save_mode = [answer], list(saves)
    got = owner.step(w)
    assert got["state"] == "receipt-unsaved" and got["receipt"]["outcome"] == {"ok": "accepted"}.get(answer, answer) and got["receipt"]["op"] == w.state["open"]["id"]
    assert w.state["open"]["outcome"] == "dispatching"
    handed = owner.step(w, receipt=got["receipt"])
    assert handed["state"] == "recorded" and owner.step(w, receipt=got["receipt"])["state"] == "recorded"      # handed in twice changes nothing
    if answer == "unsent":                               # nothing went out: the entry is closed as never launched, and the stop is still to do
        assert phase(w) == "waiting" and w.state["open"] is None and ("scale", 0) not in w.calls and w.state["done"][-1]["what"] == "task count never launched"
        return
    run(w)
    assert phase(w) == ends and w.calls.count(("scale", 0)) == 1


def test_a_receipt_handed_in_late_resolves_the_unresolved_cycle_and_one_kept_after_all_is_found_by_reading():
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    w.save_mode = ["ok", "unknown-lost", "unknown-lost"]
    got = owner.step(w)
    run(w)
    assert phase(w) == "unresolved"                      # journalled, no receipt: it may have been sent
    other = dict(got["receipt"], op="another-operation")
    refused = owner.step(w, receipt=other)               # a receipt is for ITS operation, by id: one for no operation the state knows is stale
    assert refused["state"] == "stale" and "receipt" not in refused and w.state["open"]["outcome"] == "dispatching"
    assert owner.step(w, receipt=got["receipt"])["state"] == "recorded" and phase(w) == "stopping" and w.state["why"] is None
    run(w)
    assert phase(w) == "asleep"
    w2 = World()                                         # the first write WAS kept and only its answer lost: reading back finds it
    w2.want["sleep"] = 1
    run(w2)
    w2.clock += 121
    w2.save_mode = ["ok", "unknown-kept"]
    assert owner.step(w2)["state"] == "progress" and w2.state["open"]["outcome"] == "accepted"
    w3 = World()                                         # the journalling write itself unanswered and kept: only this call knows nothing was sent
    w3.want["sleep"] = 1
    run(w3)
    w3.clock += 121
    w3.save_mode = ["unknown-kept"]
    got = owner.step(w3)
    assert got["state"] == "store-unknown" and ("scale", 0) not in w3.calls and w3.state["open"] is None and phase(w3) == "waiting"


def unanswered(count, applied=True):
    """A change of the task count that was sent and not answered: the stop (count 0) or the start (count 1)."""
    if count == 0:
        w = waiting_world()
        w.clock += 121
    else:
        w = asleep_world()
        w.want["wake"] = 1
    w.scale_mode = ["lost-applied" if applied else "lost-not-applied"]
    run(w)
    assert phase(w) == "unresolved" and w.state["open"]["outcome"] == "unknown" and w.state["open"]["count"] == count and w.calls.count(("scale", count)) == 1
    return w


def late(w, outcome, detail="the request's own answer, which came late"):
    return {"op": w.state["open"]["id"], "kind": "scale", "outcome": outcome, "detail": detail}


@pytest.mark.parametrize("count", [0, 1])
def test_a_late_acceptance_settles_a_change_of_the_task_count_that_was_recorded_as_unanswered(count):
    """Trace 30 (I3, v .10): the request's own answer comes after the operation was recorded
    as unanswered. Handed in, it takes the cycle out of unresolved and on; the same receipt again changes nothing; a
    receipt for another operation is not this one's."""
    w = unanswered(count)
    receipt = late(w, "accepted")
    version, state = w.version, copy.deepcopy(w.state)
    stray = owner.step(w, receipt=dict(receipt, op="another-operation"))      # no operation the state knows: stale, behind the fence (trace 34)
    assert stray["state"] == "stale" and "no operation with that id" in stray["text"] and "none can appear any more" in stray["text"] and "receipt" not in stray
    assert (w.version, w.state) == (version + 1, state)                      # the fence: the state as it was, one version further
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "recorded" and "is in the owner's state" in got["text"] and w.state["open"]["outcome"] == "accepted"
    assert phase(w) == ("stopping" if count == 0 else "starting") and w.state["why"] is None
    version, state = w.version, copy.deepcopy(w.state)
    assert owner.step(w, receipt=receipt)["state"] == "recorded" and (w.version, w.state) == (version, state)
    run(w)
    assert phase(w) == ("asleep" if count == 0 else "awake") and w.calls.count(("scale", count)) == 1
    again = owner.step(w, receipt=receipt)               # after its operation completed, the entry it made holds that answer
    assert again["state"] == "recorded" and "its operation is closed" in again["text"]
    assert owner.step(w, receipt=dict(receipt, outcome="refused"))["state"] == "stale"      # and no other answer


def test_a_receipt_of_a_change_that_was_never_launched_is_held_by_the_entry_it_made():
    w = waiting_world()
    w.clock += 121
    w.scale_mode = ["unsent"]
    run(w)
    made = w.state["done"][-1]
    assert made["what"] == "task count never launched" and phase(w) == "waiting"
    receipt, version = {"op": made["op"], "kind": "scale", "outcome": "unsent", "detail": "never sent by its caller"}, w.version
    assert owner.step(w, receipt=receipt)["state"] == "recorded" and owner.step(w, receipt=dict(receipt, outcome="accepted"))["state"] == "stale" and w.version == version


def test_an_unanswered_change_whose_receipt_was_kept_without_an_answer_is_found_by_reading():
    w = waiting_world()
    w.clock += 121
    w.scale_mode, w.save_mode = ["lost-applied"], ["ok", "unknown-kept"]
    got = owner.step(w)
    assert got["state"] == "unresolved" and "receipt" not in got and w.state["open"]["outcome"] == "unknown" and phase(w) == "unresolved"


@pytest.mark.parametrize("count", [0, 1])
def test_a_late_refusal_of_an_unanswered_change_halts_as_a_refusal_in_time_does(count):
    w = unanswered(count, applied=False)
    receipt = late(w, "refused", "ServiceNotActiveException")
    got = owner.step(w, receipt=receipt)
    assert got["state"] == "recorded" and phase(w) == "halted" and w.state["open"] is None and w.state["goal"] is None
    assert "refused the task count" in w.state["why"] and w.state["done"][-1]["what"] == "task count refused" and w.state["done"][-1]["op"] == receipt["op"]
    version = w.version
    assert owner.step(w, receipt=receipt)["state"] == "recorded" and w.version == version      # the entry that a refusal makes holds it
    other = owner.step(w, receipt=dict(receipt, outcome="accepted"))                           # closed, and not by an acceptance: stale
    assert other["state"] == "stale" and "its operation is closed (task count refused)" in other["text"] and w.version == version
    run(w)
    assert phase(w) == "halted" and w.calls.count(("scale", count)) == 1      # closed stays closed, and nothing is sent again by itself


@pytest.mark.parametrize("outcome", ["unknown", "unsent"])
def test_a_receipt_that_says_less_settles_nothing_of_an_unanswered_change(outcome):
    w = unanswered(1)
    version, state = w.version, copy.deepcopy(w.state)
    got = owner.step(w, receipt=late(w, outcome))
    assert got["state"] == ("recorded" if outcome == "unknown" else "stale") and (w.version, w.state) == (version, state)      # never applied
    assert "its operation is recorded as unknown" in got["text"] and ("changes nothing and is not recorded" in got["text"]) == (outcome == "unsent")
    assert run(w)[1]["state"] == "unresolved" and w.calls.count(("scale", 1)) == 1


@pytest.mark.parametrize("outcome", ["accepted", "refused", "unknown", "unsent"])
def test_no_receipt_changes_an_accepted_change_of_the_task_count(outcome):
    w = stopping_world()
    version, state = w.version, copy.deepcopy(w.state)
    got = owner.step(w, receipt=late(w, outcome, "another answer"))
    assert got["state"] == ("recorded" if outcome == "accepted" else "stale") and (w.version, w.state) == (version, state) and state["open"]["outcome"] == "accepted"
    assert "its operation is recorded as accepted" in got["text"] and ("receipt" not in got) and got["again"]


@pytest.mark.parametrize("saves, said, outcome", [(["unknown-lost"], "recorded", "accepted"), (["unknown-kept"], "recorded", "accepted"), (["conflict"], "recorded", "accepted"),
                                                  (["raise"], "recorded", "accepted"), (["unknown-lost", "unknown-lost"], "receipt-unsaved", "unknown")])
def test_a_late_receipt_is_never_called_recorded_while_the_state_read_back_says_unanswered(saves, said, outcome):
    """A save that is not answered is read back: an unanswered entry with the same id is NOT the receipt. It is written
    once more; and when that fails too, the receipt goes back to the caller."""
    w = unanswered(1)
    receipt = late(w, "accepted")
    w.save_mode = list(saves)
    got = owner.step(w, receipt=receipt)
    assert got["state"] == said and w.state["open"]["outcome"] == outcome and (got.get("receipt") == receipt) == (said == "receipt-unsaved")
    assert owner.step(w, receipt=receipt)["state"] == "recorded" and w.state["open"]["outcome"] == "accepted"


def test_the_wait_counts_from_after_the_confirming_call():
    """Invariant I8."""
    w = World()
    w.want["sleep"] = 1
    w.mover_takes = 30.0
    run(w)
    assert phase(w) == "waiting" and w.clock == 1030.0 and w.state["deadline"] == 1150.0


def test_no_task_while_the_service_wants_one_is_waited_for_and_the_replacement_adopted():
    """ECS is between the old task and the new one."""
    w = World()
    old = w.task
    w.task = None
    for _ in range(4):
        seen, last = run(w)
        assert last["state"] == "pending" and phase(w) == "awake" and w.calls == []
    w.task = old
    w.replace()
    run(w)
    assert phase(w) == "awake" and w.state["task"] == w.task["arn"] and not w.app["closed"]


def test_a_replacement_seen_while_an_accepted_stop_completes_is_brought_up_afterwards_without_a_visitor():
    """I10: the stop is finished; then the wake path runs by the recorded obligation."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    w.scale_mode = ["slow"]
    run(w)
    bound = w.state["task"]
    w.replace()                                          # ECS put a new task there in between; the accepted stop will take it too
    run(w)
    assert phase(w) == "stopping" and w.state["affected"] == [w.task["arn"]]
    w.stopped.append(bound)                              # the bound task is stopped; the other one still runs: not asleep yet
    assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"
    w.stop_task()
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 1 and w.state["wake"] == {"pending": 0, "served": 0} and w.state["goal"] is None
    assert w.calls.index(("scale", 0)) < w.calls.index(("scale", 1))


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
    gone, w.task = w.task, None                          # absent from the running tasks is not yet "read as STOPPED"
    assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"
    w.stopped.append(gone["arn"])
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


def test_a_service_between_two_tasks_is_waited_for_and_a_task_of_another_definition_is_not_adopted():
    w = World()
    w.replace()
    w.pending = 1                                        # the new task runs and another is still starting: not one task yet
    for _ in range(3):
        assert run(w)[1]["state"] == "pending" and phase(w) == "awake" and w.calls == []
    w.pending = 0
    w.task["definition"] = "testrobin:65"                # not the definition the service selects: its replacement is on its way
    seen, last = run(w)
    assert last["state"] == "pending" and "not of the definition it selects" in last["text"] and phase(w) == "awake" and w.calls == [] and w.app["closed"]


def test_a_receipt_the_mover_gives_back_at_the_hand_in_is_given_to_the_caller_again():
    w = World()
    w.want["sleep"] = 1
    first, second = {"claim": "a" * 32, "outcome": "accepted", "detail": "/change/C1"}, {"claim": "a" * 32, "outcome": "accepted", "detail": "/change/C1", "again": True}
    w.mover_script = [{"state": "receipt-unsaved", "text": "could not be written", "receipt": first}]
    run(w)
    w.mover = lambda want, given: {"state": "receipt-unsaved", "text": "still not written", "receipt": second}
    got = owner.step(w)
    assert got["state"] == "receipt-unsaved" and got["receipt"] == second and w.state["held"] == first


def test_the_way_back_with_no_task_starts_one_and_consumes_the_sleep():
    w = World()
    w.want["sleep"] = 5
    run(w)
    assert phase(w) == "waiting"
    leave(w, 1)                                          # v .17: latched at once; while the service is between two tasks its way up waits
    w.pending = 1
    assert run(w)[1]["state"] == "pending" and phase(w) == "waiting" and w.state["route"] == "leaving" and w.state["left"] is None
    w.pending = 0
    w.task, w.desired = None, 0                          # the task is gone and nothing is wanted of the service
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 1 and ("scale", 0) not in w.calls and w.state["sleep_seen"] == 5
    assert w.state["left"]["seq"] == 1 and w.state["left"]["task"] == w.task["arn"]
    assert run(w)[1]["state"] == "idle" and len([c for c in w.calls if c[0] == "gate" and c[1] == "closed"]) == 1


def waiting_world():
    w = World()
    w.want["sleep"] = 1
    run(w)
    assert phase(w) == "waiting"
    return w


@pytest.mark.parametrize("unsettle", [lambda w: setattr(w, "pending", 1), lambda w: setattr(w, "selected", "testrobin:67")])
@pytest.mark.parametrize("at", ["closing", "opening", "deadline"])
def test_a_task_that_is_still_the_bound_one_does_not_make_an_unsettled_service_settled(unsettle, at):
    """With another task pending, or another definition selected, the bound task's gate
    is not commanded and the service is not stopped."""
    if at == "closing":
        w = World()
        w.want["sleep"] = 1
        owner.step(w)
    elif at == "opening":
        w = World()
        w.replace()
        for _ in range(3):
            owner.step(w)
    else:
        w = waiting_world()
        w.clock += 121
    before = list(w.calls)
    unsettle(w)
    for _ in range(3):
        seen, last = run(w)
        assert last["state"] == "pending" and "not settled" in last["text"] and w.calls == before
    w.pending, w.selected = 0, "testrobin:66"
    run(w)
    assert len(w.calls) > len(before)


@pytest.mark.parametrize("gone", [False, True])
def test_the_way_back_from_awake_reads_the_task_that_is_there_and_proves_it(gone):
    """The cached phase 'awake' is no proof (v .17: a leave latched at awake proves the task that is there)."""
    w = World()
    w.replace()                                          # ECS replaced the task; the owner has not looked since; the new one is closed
    if gone:
        w.task = None
    leave(w, 7)
    seen, last = run(w)
    if gone:
        assert last["state"] == "pending" and w.state["route"] == "leaving" and w.state["left"] is None and phase(w) == "awake"      # no witness while no app runs
        w.replace()
        run(w)
    assert phase(w) == "awake" and w.state["task"] == w.task["arn"] and w.state["start"] == w.task["start"] and not w.app["closed"]
    assert w.state["left"]["task"] == w.task["arn"] and not [c for c in w.calls if c[0] == "scale"]      # proved and opened; nothing scaled
    w.alb = True
    back(w, 1)
    run(w)
    assert w.state["route"] == "alb" and w.state["back_done"]["seq"] == 1 and w.state["back_done"]["task"] == w.task["arn"]


def test_every_task_seen_during_an_accepted_stop_must_read_as_stopped():
    """The replacement vanishes from the running tasks and is not among the stopped ones."""
    w = waiting_world()
    w.clock += 121
    w.scale_mode = ["slow"]
    run(w)
    original = w.state["task"]
    w.replace()
    replacement = w.task["arn"]
    run(w)
    w.stopped.append(original)
    w.task = None
    for _ in range(3):
        assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"
    w.stopped.append(replacement)
    owner.step(w)
    assert phase(w) == "asleep" and bare(w.state["goal"]) == {"kind": "recover"} and w.state["done"][-1]["also_stopped"] == [replacement] and isinstance(w.state["goal"]["since"], float)


def stopping_world():
    """An accepted stop that has not completed: the bound task still runs, and is the one task listed."""
    w = waiting_world()
    w.clock += 121
    w.scale_mode = ["slow"]
    run(w)
    assert phase(w) == "stopping" and w.state["open"]["outcome"] == "accepted" and w.service()["listed"] == [w.state["task"]]
    return w


def test_two_tasks_listed_at_once_during_an_accepted_stop_are_both_remembered_and_each_owes_its_stopped_reading():
    """The bound task has stopped and two replacements are listed at once, so
    that no single task can be named. Both are remembered in the step that sees them, in ONE write and before anything
    else; they leave the list before they read as stopped, and asleep is not written until each of them does; then
    the app is brought up again, with no visitor."""
    w = stopping_world()
    bound = w.state["task"]
    w.stop_task()
    w.crowd_stops = False                                # a task that leaves the list is not yet shown as stopped
    w.crowd = 2
    first, second = w.others
    version, calls = w.version, list(w.calls)
    got = owner.step(w)
    assert (got["state"], got["again"], w.version, w.state["affected"], w.calls) == ("progress", True, version + 1, [first, second], calls)
    assert w.service()["task"] is None and phase(w) == "stopping"      # no single task was ever named
    assert run(w)[1]["state"] == "pending" and w.version == version + 1      # nothing new is listed: nothing is written again
    w.crowd = 0
    for _ in range(3):
        assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"      # gone from the list is not stopped
    w.stopped.append(first)
    assert run(w)[1]["state"] == "pending" and phase(w) == "stopping"          # one of the two is not both
    w.stopped.append(second)
    owner.step(w)
    assert phase(w) == "asleep" and bare(w.state["goal"]) == {"kind": "recover"} and w.state["done"][-1]["also_stopped"] == [first, second] and w.state["affected"] == []
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 1 and w.state["goal"] is None and w.state["task"] == w.task["arn"] != bound


def test_only_what_is_new_in_the_listing_is_written_and_the_bound_task_is_never_among_the_affected():
    w = stopping_world()                                 # the bound task still runs and is listed: that is no replacement
    version = w.version
    assert run(w)[1]["state"] == "pending" and w.version == version and not w.state.get("affected")
    w.crowd = 1                                          # another task beside it
    owner.step(w)
    assert w.state["affected"] == w.others and w.version == version + 1
    w.crowd = 2                                          # and one more: only the new one is added
    real = w.service
    w.service = lambda: dict(real(), listed=real()["listed"] * 2)      # a list that names a task twice names it once
    owner.step(w)
    assert w.state["affected"] == w.others and len(set(w.others)) == 2 and w.version == version + 2
    assert run(w)[1]["state"] == "pending" and w.version == version + 2 and w.state["task"] not in w.state["affected"]


@pytest.mark.parametrize("listed", ["absent", None, "arn", ("arn",), [None], [""], [7], {"arn": 1}])
@pytest.mark.parametrize("at", ["awake", "stopping", "asleep"])
def test_a_reading_that_does_not_say_which_tasks_the_service_lists_is_no_reading(listed, at):
    """Trace 28: a missing or malformed list is never taken for an empty one, in any phase. With a sleep wanted while
    awake, a stop completing, and a start wanted while asleep: the call stops, and nothing is written or sent."""
    w = {"awake": World, "stopping": stopping_world, "asleep": asleep_world}[at]()
    if at == "asleep":                                   # a start wanted while asleep: a wake latched before this reading
        w.want["wake"], w.state["wake"] = 1, {"pending": 1, "served": 0}
    else:
        w.want.update({"awake": {"sleep": w.want["sleep"] + 1}, "stopping": {}}[at])
    if at == "stopping":
        w.stop_task()                                    # with an empty list this reading would complete the stop
    real = w.service

    def spoiled():
        snap = real()
        snap.pop("listed") if listed == "absent" else snap.update(listed=listed)
        return snap
    w.service = spoiled
    version, state, calls = w.version, copy.deepcopy(w.state), list(w.calls)
    for _ in range(2):
        got = owner.step(w)
        assert got["state"] == "stopped" and "does not say which tasks it lists" in got["text"] and (w.version, w.state, w.calls) == (version, state, calls)
    w.service = real
    run(w)
    assert w.version > version and phase(w) != state["phase"]


def test_after_the_way_back_a_replacement_is_recovered_through_the_public_name_not_the_origin_name():
    """In v .17: after the back (route alb, no route work) a replacement is proved through the public name."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    run(w)
    assert phase(w) == "asleep"
    return_to_alb(w, 1, 2)
    assert phase(w) == "awake"
    movers = len([c for c in w.calls if c[0] == "mover"])
    w.replace()
    run(w)
    assert phase(w) == "awake" and w.state["task"] == w.task["arn"] and not w.app["closed"] and len([c for c in w.calls if c[0] == "mover"]) == movers


@pytest.mark.parametrize("goal", ["leave", "recover", "wake"])
def test_a_start_that_was_never_launched_does_not_finish_what_it_was_for(goal):
    """v .17: a leave's goal like the others."""
    w = waiting_world()
    w.clock += 121
    if goal == "recover":
        w.scale_mode = ["slow"]
        run(w)
        original = w.state["task"]
        w.replace()
        run(w)
        w.stopped.append(original)
        w.stop_task()
        owner.step(w)
    else:
        run(w)
    assert phase(w) == "asleep"
    if goal == "leave":
        leave(w, 4)
        owner.step(w)                                    # the latch (2b)
    if goal == "wake":
        w.want["wake"] = 2
        owner.step(w)
    w.scale_mode = ["unsent", "unsent"]
    owner.step(w), owner.step(w)
    assert phase(w) == "asleep" and ("scale", 1) not in w.calls and w.state["goal"]["kind"] == goal
    run(w)
    assert phase(w) == "awake" and w.task is not None and not w.app["closed"] and w.state["goal"] is None


def test_a_way_back_over_an_unanswered_close_keeps_the_close_in_the_envelope_until_the_open_is_confirmed():
    """Its scope note: this IS the gate's supersession, and both commands are kept."""
    w = World()
    w.want["sleep"] = 1
    w.gate_mode = ["lost-after"]                         # the close applied; its answer was lost
    run(w)
    assert phase(w) == "closing" and w.app["closed"]
    close = w.state["open"]["commands"][0]
    leave(w, 1)                                          # v .17: a leave latched in closing; its way up carries the close
    owner.step(w), owner.step(w)                         # the latch, then the cycle void with the close carried
    assert phase(w) == "publishing" and w.state["carried"] == [close]
    owner.step(w)                                        # the name confirmed for the bound task
    assert phase(w) == "proving"
    owner.step(w)
    assert phase(w) == "opening" and w.state["open"]["commands"][0] == close and w.state["open"]["commands"][1]["seq"] > close["seq"]
    w.gate_mode = ["lost-after"]                         # the open's answer is lost too: both stay, the same open is repeated
    owner.step(w)
    assert phase(w) == "opening" and len(w.state["open"]["commands"]) == 2
    run(w)
    assert phase(w) == "awake" and not w.app["closed"] and w.state["done"][-1]["superseded"] == [close["seq"]] and w.state["carried"] == []
    opens = [c for c in w.calls if c[0] == "gate" and c[1] == "open"]
    assert len(opens) == 2 and opens[0][2] == opens[1][2]


def test_a_start_for_the_way_back_goes_straight_to_proving():
    """The route decides where an accepted start goes: with the way back in force the origin name is not the next step,
    and nothing has to be abandoned to find that out."""
    w = waiting_world()
    w.clock += 121
    run(w)
    assert phase(w) == "asleep"
    w.state.update(route="alb", prepared=None)           # v .17: under route alb with no route work (as after a back)
    w.want["wake"], w.alb = 1, True
    owner.step(w)                                        # the wake latched
    owner.step(w)                                        # the start is journalled, sent and accepted
    assert phase(w) == "starting" and w.state["route"] == "alb"
    done = len(w.state["done"])
    owner.step(w)
    assert phase(w) == "proving" and [d["what"] for d in w.state["done"][done:]] == ["started"]
    run(w)
    assert phase(w) == "awake" and "abandoned" not in [d["what"] for d in w.state["done"][done:]]


def test_the_way_back_is_taken_up_again_by_its_goal_when_its_start_was_never_launched_before_asleep():
    """The intent is marked as seen when its start is journalled; a start that never went out, from a phase that is not
    asleep, leaves the goal, and the goal brings the owner back to it."""
    w = waiting_world()
    w.task, w.desired = None, 0                          # the task is gone and nothing is wanted of the service
    leave(w, 4)                                          # v .17: the leave's goal, as the back's was
    w.scale_mode = ["unsent"]
    owner.step(w), owner.step(w)                         # the latch; the start that never went out
    assert phase(w) == "waiting" and w.state["leave_seen"] == 4 and bare(w.state["goal"]) == {"kind": "leave", "seq": 4} and ("scale", 1) not in w.calls
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 1 and ("scale", 0) not in w.calls and not w.app["closed"] and w.state["goal"] is None


@pytest.mark.parametrize("desired", [0, 2])
def test_an_accepted_start_whose_service_wants_another_count_stops_the_call(desired):
    w = waiting_world()
    w.clock += 121
    run(w)
    w.want["wake"] = 1
    owner.step(w), owner.step(w)                         # latched; the start journalled, sent and accepted
    assert phase(w) == "starting" and w.state["open"]["outcome"] == "accepted"
    w.desired, before = desired, list(w.calls)
    for _ in range(3):
        got = owner.step(w)
        assert got["state"] == "stopped" and "somebody else changed it" in got["text"] and phase(w) == "starting" and w.calls == before
    w.desired = 1
    run(w)
    assert phase(w) == "awake"


@pytest.mark.parametrize("desired", [0, 2])
@pytest.mark.parametrize("at", ["awake", "closing", "deadline"])
def test_a_task_phase_whose_service_wants_another_count_stops_the_call(at, desired):
    if at == "awake":
        w = World()
        w.want["sleep"] = 1
    elif at == "closing":
        w = World()
        w.want["sleep"] = 1
        owner.step(w)
    else:
        w = waiting_world()
        w.clock += 121
    w.desired, before, was = desired, list(w.calls), phase(w)
    for _ in range(3):
        got = owner.step(w)
        assert got["state"] == "stopped" and "somebody else changed it" in got["text"] and phase(w) == was and w.calls == before
    w.desired = 1
    run(w)
    assert len(w.calls) > len(before)


@pytest.mark.parametrize("left", ["pending", "desired", "running"])
def test_stopped_evidence_for_every_task_is_not_asleep_while_the_service_still_shows_one(left):
    """Asleep needs the service's own counts beside the tasks' terminal evidence."""
    w = waiting_world()
    w.clock += 121
    w.scale_mode = ["slow"]
    run(w)
    task = w.task
    w.stopped.append(task["arn"])
    if left != "running":                                # "running": the list says STOPPED and the task is still counted as running
        w.task = None
    if left == "pending":
        w.pending = 1
    if left == "desired":
        w.desired = 1
    for _ in range(3):
        assert run(w)[1]["state"] == "pending" and phase(w) == "stopping" and w.state["open"]["outcome"] == "accepted"
    w.task, w.pending, w.desired = None, 0, 0
    run(w)
    assert phase(w) == "asleep" and w.calls.count(("scale", 0)) == 1


def test_a_start_the_service_refuses_halts_and_is_not_sent_again_until_a_new_back_intent():
    """A refusal is the service's own answer that nothing was applied: it ends what the start was for, whatever that
    was, and only a NEW back intent takes it up. A pending wake is kept."""
    w = waiting_world()
    w.task, w.desired = None, 0                          # the leave's way up, from a phase that is not asleep
    leave(w, 4)
    w.scale_mode = ["refused"] * 3
    for _ in range(3):
        run(w)
    assert phase(w) == "halted" and w.calls.count(("scale", 1)) == 1 and w.state["goal"] is None and "refused the task count 1" in w.state["why"]
    assert bare(w.state["done"][-1]["for"]) == {"kind": "leave", "seq": 4}
    assert (w.state["halt"]["kind"], w.state["halt"]["count"], w.state["halt"]["after"]) == ("count-refused", 1, 0) and w.state["route_work"]["seq"] == 4
    w.scale_mode = []                                    # v .17, rule 9: only an explicit retry of the same leave takes it up
    w.want["route"] = {"kind": "retry", "seq": 1, "epoch": "e1", "gen": w.state["route_gen"], "leave": 4, "old": False}
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 2 and w.state["retry_seen"] == 1 and w.state["leaving"]["retry"] == 1
    assert w.state["left"]["seq"] == 4 and w.state["halt"] is None
    w = waiting_world()                                  # and a wake, from asleep
    w.clock += 121
    run(w)
    w.want["wake"] = 1
    w.scale_mode = ["refused"] * 3
    for _ in range(3):
        run(w)
    assert phase(w) == "halted" and w.calls.count(("scale", 1)) == 1 and w.state["goal"] is None and w.state["wake"] == {"pending": 1, "served": 0}
    w.scale_mode = []
    leave(w, 1)                                          # v .17: a halted owner is never quiet: a leave latches and brings the app up
    run(w)
    assert phase(w) == "awake" and w.state["wake"] == {"pending": 1, "served": 1} and w.state["left"]["seq"] == 1


def test_an_open_that_is_journalled_and_not_confirmed_is_repeated_and_never_followed_by_a_third():
    """I3's "never a third", for the two ways a second open could be made: the way back asked again while its open is
    unanswered, and the way back over an unanswered reopen. The same command and number are repeated."""
    w = World()
    w.want["sleep"] = 1
    w.gate_mode = ["lost-after"]                         # the close applied, its answer lost
    run(w)
    close = w.state["open"]["commands"][0]
    leave(w, 1)
    for _ in range(4):
        owner.step(w)                                    # the latch; the cycle void (the close carried); the name; the open journalled over the close
    assert phase(w) == "opening"
    w.gate_mode = ["lost-after"]
    owner.step(w)                                        # the open applied, its answer lost
    first = w.state["open"]["commands"][-1]
    leave(w, 2)                                          # the operator asks again: under leaving a later leave is only seen (rule 4)
    w.gate_mode = ["lost-after"]
    owner.step(w), owner.step(w)                         # seen; the same open repeated, its answer lost again
    assert phase(w) == "opening" and w.state["open"]["commands"] == [close, first]      # the same envelope, the same open
    run(w)
    opens = [c for c in w.calls if c[0] == "gate" and c[1] == "open"]
    assert phase(w) == "awake" and not w.app["closed"] and w.state["leave_seen"] == 2 and w.state["left"]["seq"] == 1 and len({o[2] for o in opens}) == 1
    assert w.state["done"][-1]["superseded"] == [close["seq"]]
    w = World()                                          # a busy close confirmed, the reopen's answer lost, then the way back
    w.app["work"]["run_tasks"] = 1
    w.want["sleep"] = 1
    w.gate_mode = ["ok", "lost-after"]
    run(w)
    assert phase(w) == "reopening"
    reopen = w.state["open"]["commands"][-1]
    leave(w, 1)                                          # v .17: a leave over the unanswered reopen repeats that very open
    run(w)
    opens = [c for c in w.calls if c[0] == "gate" and c[1] == "open"]
    assert phase(w) == "awake" and not w.app["closed"] and {o[2] for o in opens} == {reopen["seq"]} and w.state["left"]["seq"] == 1


def asleep_world():
    """Asleep after one sleep; nothing is wanted."""
    w = World()
    w.want["sleep"] = 1
    run(w)
    w.clock += 121
    run(w)
    assert phase(w) == "asleep" and w.task is None and w.desired == 0 and ("scale", 1) not in w.calls
    return w


SHAPES = {"two running tasks": (2, 0, [], 0), "one pending task": (0, 1, [], 0), "one task listed while every count reads 0": (0, 0, [ARN.format(800)], 0),
          "one task that still runs and is no longer listed": (0, 0, [], 1)}


@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize("asked", ["wake", "leave"])
def test_a_start_is_sent_only_to_a_service_that_is_positively_empty(shape, asked):
    """The adapter's contract, section 12.1, from two offline probes of 2026-12-02: no single task is not
    no task. With two running tasks, or one that is pending, or one that is only listed yet (the owner's contract v .9:
    "no task" is said of the list), or one that ECS is stopping and still counts as running, at desired 0, nothing is
    started and nothing is written, from asleep and on the way back alike; once the service is empty the start goes
    out, once."""
    w = asleep_world()
    if asked == "leave":                                 # the leave's way up from a phase that is not asleep, with no task and none wanted
        w.state.update(phase="halted", why="a refusal")
        leave(w, 1)
    else:
        w.want[asked] = 1
    w.crowd, w.pending, w.lagging, w.draining = SHAPES[shape]
    run(w)                                               # a wake is latched first; then the call stops
    version, state = w.version, copy.deepcopy(w.state)
    got = run(w)[1]
    assert got["state"] == "stopped" and ("not empty" in got["text"] or "shows desired 0" in got["text"])
    assert ("scale", 1) not in w.calls and (w.version, w.state) == (version, state)
    w.crowd, w.pending, w.lagging, w.draining = 0, 0, [], 0
    run(w)
    assert phase(w) == "awake" and w.calls.count(("scale", 1)) == 1 and not w.app["closed"]


def test_a_task_whose_definition_is_not_the_reviewed_launch_is_not_adopted():
    """The adapter's contract, sections 4 and 12.4: the adapter's own reason against a definition comes before the
    owner's checks. A replacement of such a definition stays closed and the cycle halts with that reason; so does a
    task the owner started."""
    w = World()
    w.unadoptable = "its container has a command of its own"
    w.replace()                                          # ECS replaces the task while the owner says awake
    run(w)
    assert phase(w) == "halted" and "not the reviewed launch: its container has a command of its own" in w.state["why"]
    assert w.app["closed"] and not [c for c in w.calls if c[0] == "gate"]
    w = asleep_world()
    w.unadoptable, w.want["wake"] = "an image named by tag", 1
    run(w)
    assert phase(w) == "halted" and "an image named by tag" in w.state["why"] and w.app["closed"] and w.calls.count(("scale", 1)) == 1
    assert w.state["wake"] == {"pending": 1, "served": 0}        # the visitor's wake is still pending


BAD_EVIDENCE = {
    "none": None,
    "for another target": {"target": ["live", "18.117.5.99"]},
    "a target that is a mapping whose keys read like the target": {"target": {"parked": 0, None: 0}},
    "a target that is a text": {"target": "parked"},
    "without a journal version": {"version": None},
    "not confirmed by its id": {"confirmed": "servers"},
    "without a claim": {"claim": None},
    "without a change id": {"id": ""},
    "a revision that is no number": {"revision": True},
}


def test_on_the_publishing_side_a_done_is_taken_only_with_evidence_whose_target_is_a_list_for_the_address_asked():
    """The evidence's target is an explicit list or tuple; a mapping whose keys happen to
    read as mode and address, a text, a shorter list or another address advance nothing while the name is published."""
    w = asleep_world()
    w.want["wake"] = 1
    for _ in range(20):
        if phase(w) == "publishing":
            break
        owner.step(w)
    address = w.state["address"]
    assert phase(w) == "publishing" and address and w.state["name"]["target"] == ["parked", None]
    for target in ({"live": 0, address: 0}, "live", ["live"], ["live", "18.117.5.99"], ["parked", None]):
        w.mover_script = [{"state": "done", "text": "confirmed", "evidence": dict(w.evidence(("live", address)), target=target)}]
        got = owner.step(w)
        assert got["state"] == "stopped" and "without complete evidence" in got["text"], target
        assert phase(w) == "publishing" and w.state["name"]["target"] == ["parked", None] and w.app["closed"], target
    run(w)                                               # asked again, the mover gives what its done rests on
    assert phase(w) == "awake" and w.state["name"]["target"] == ["live", address]


@pytest.mark.parametrize("what", list(BAD_EVIDENCE))
def test_the_names_done_is_taken_only_with_complete_evidence_for_the_target_asked(what):
    """The contract's I1 and trace 25 (the adapter's contract, section 12, change 2): the mover says what its done rests
    on, and a done without that, or with evidence of something else, advances nothing; the call stops."""
    w = World()
    w.want["sleep"] = 1
    good = w.evidence(("parked", None))
    bad = None if BAD_EVIDENCE[what] is None else {**good, **BAD_EVIDENCE[what]}
    w.mover_script = [{"state": "done", "text": "confirmed", **({"evidence": bad} if bad is not None else {})}]
    seen, got = run(w)
    assert got["state"] == "stopped" and "without complete evidence" in got["text"] and phase(w) == "parking"
    assert w.state.get("deadline") is None and "name" not in w.state and ("scale", 0) not in w.calls
    run(w)                                               # the mover asked again, now with what its done rests on
    assert phase(w) == "waiting" and w.state["name"]["target"] == ["parked", None]


def test_the_evidence_of_the_name_is_kept_in_the_transition_that_consumes_it():
    w = World()
    w.want["sleep"] = 1
    run(w)
    parked = w.state["name"]
    assert phase(w) == "waiting" and parked == w.evidence(("parked", None)) and parked["version"] == 21 and parked["revision"] == 9
    w.clock += 121
    run(w)
    w.want["wake"] = 1
    run(w)
    live = w.state["name"]
    assert phase(w) == "awake" and live["target"] == ["live", w.task["address"]] and (live["revision"], live["version"]) == (10, 22)
    assert live["claim"] != parked["claim"] and live["id"] != parked["id"] and live["confirmed"] == "insync"


def test_a_goal_keeps_the_time_it_was_first_set_across_starts_that_were_never_launched():
    """The adapter's contract, section 5 and section 12, change 5 (trace 26): a new attempt does not renew the goal's
    beginning, so that an operator's ten minutes count from the real one."""
    w = asleep_world()
    w.want["wake"], w.scale_mode = 1, ["unsent", "unsent"]
    run(w)
    first = w.state["goal"]["since"]
    assert phase(w) == "asleep" and bare(w.state["goal"]) == {"kind": "wake", "seq": None} and first == w.clock
    w.clock += 45
    run(w)                                               # never launched a second time
    assert phase(w) == "asleep" and w.state["goal"]["since"] == first and w.calls.count(("scale", 1)) == 0
    w.clock += 45
    run(w)
    assert phase(w) == "awake" and w.state["goal"] is None and w.calls.count(("scale", 1)) == 1
    leave(w, 1)                                          # v .17: a leave asked of an app that is awake: its goal begins now
    w.gate_mode = ["lost-before"]
    run(w)
    assert bare(w.state["goal"]) == {"kind": "leave", "seq": 1} and w.state["goal"]["since"] == w.clock == w.state["leaving"]["since"]
