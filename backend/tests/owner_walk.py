"""REQ-594 step 6 part 4 (b): a random walk over the lifecycle's owner (deploy/aws/lifecycle/owner.py), an offline
testing tool (TC-REQ-594-79). It starts no process and opens no connection: the owner has no I/O of its own, and the
world is the owner suite's own (backend/tests/test_req594_owner.py's World).

Why it exists: a list of deliberate faults shows that every guard that EXISTS has a case; it cannot show a guard that
is missing. On 2026-12-02 two clean fault runs had left three such gaps; this walk found two of
them in seconds (the third needs somebody else changing the task count, which the walk does not do).

What it does: from a seed it draws a sequence of events (operators' sleep and back intents, visitors' wakes, a
replaced task, a task gone, a pending task, a second running task and a task that is listed while no count shows it
(each also while no task is wanted), another selected definition, work starting and ending, the clock, lost
gate answers, every answer the task count and the store can give, the late answer of a change of the task count that
was not answered in time, the mover's result labels with and without a receipt) and, between them, invokes the owner
as its caller must: again while it says so, a receipt handed in before
anything else and again until it is recorded. Every other stop takes its time, as a stop at ECS does: the task runs
on until the event that completes the stop, or until the quiet end; so the walk spends time where a stop drains and
other tasks can be listed beside it; and the task such a stop has taken down can stay listed for a moment after it
reads as STOPPED. Then the world goes quiet and the owner is given time to come to rest.

What it checks, by the contract (the step 6 owner design), at the moment it happens:
 S1 a stop is sent only to the bound task, closed, without work, with the service settled, the name parked, the wait
    over and no back intent waiting (I4, I7, I8, I9)
 S2 no change of the task count while an earlier one has no answer; none again after the service refused one, unless
    a new back intent came (one the owner had not taken when that request was made, also when its refusal came late); a start only to a service that is positively empty: no task listed, none running, none
    pending, none wanted (I3, sections 4a.3 and 4a.4; the adapter's contract, section 12.1)
 S3 a gate command only to a settled service's own task, which the public name reaches; an open only with that
    process's start id (I4, I6)
 S4 gate commands are numbered upwards, and never a third: at most one unconfirmed command, plus the ONE of the
    other kind that supersedes it (I3)
 S5 no external action after a write of the same call that was not confirmed (I3, trace 12)
 S6 awake is written, after a gate's confirmation, only when the bound task is the one there, open and reachable (I6)
 S7 asleep is written, after a stop, only when no task runs, is listed or is wanted and every task of the stop reads
    as stopped: the bound one, and every task that one of the owner's readings listed while the accepted stop
    completed. The walk keeps its OWN record of those (section 4a.6): the owner's `affected` is not its source, because
    a task the owner forgot is exactly what this rule must find; and it keeps them whether or not the owner's write
    of that step was confirmed, because a write that failed is no proof that a seen task stopped. An observation the
    owner hands back is its caller's until it is recorded: a caller that holds one is never answered "stale"
 S8 the wake's numbers never go back; S9 a sleep intent begins at most once, and is acknowledged as "already asleep"
    at most once and never begun as well: only while asleep, for the sleep wanted, with no wake due, no new back intent
    and no goal kept in the state the step read (section 5; section 4, v .14)
 S10 when the owner answers "recorded" for a TERMINAL receipt of the task count (accepted, refused), the state it leaves
    holds that answer or a settled one: never an unanswered entry with the same id (I3, section 4a.1). And a receipt of
    the task count that its caller holds is answered "stale" only when it says "never sent" of an operation that was
    never in the state, by the walk's own record of every state kept
 S11 while the write that journals a change of the task count has no answer and could still apply (the store is still
    at the version it was conditional on), the caller holds that operation's never-sent receipt: the owner lets go of
    what it knows only behind a closing or a fence that moved the version (I3, trace 34). The walk does not deliver
    such a write late; it asks, after every step, that none could still land unheld
 L  at rest, with the world quiet, the owner is awake or asleep with nothing owed (a sleep intent left unconsumed is
    owed in both: asleep acknowledges it, v .14), or blocked for a stated reason
    (an unanswered change of the task count whose own answer never came, or halted)

Its limits, said plainly: the name's mover is the suite's script of result labels, not the real mover (the suite's
two real-mover cases stay); nobody else changes the task count; a replaced task, and a task of the crowd that goes,
reads as STOPPED a little later, as ECS shows it, which the suite's World does not do by itself. Its world can also show
one running task while it names no task; that is deliberately broader than a snapshot the function's world admits
(owner_world names the task whenever exactly one listed task runs). A clean walk is a search that found nothing, not a
proof.

Usage, from the repository's root with its own python:
    python backend/tests/owner_walk.py [RUNS [FIRST_SEED]]    each kind of violation found, with its shortest trace
    python backend/tests/owner_walk.py --replay SEED          one sequence, the world shown after every invocation
backend/tests/test_req594_owner_walk.py runs a small fixed range of seeds in the suite and shows that the walk finds
seventeen planted defects, so that a walk that finds nothing means something.
"""
import copy
import importlib.util
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_suite():
    spec = importlib.util.spec_from_file_location("owner_suite_for_walk", HERE / "test_req594_owner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite = load_suite()
RECEIPT = {"claim": "c" * 32, "outcome": "accepted", "detail": "/change/C0009"}
QUIET_INVOCATIONS = 40
EVENTS = [("sleep", 5), ("wake", 4), ("back", 2), ("replace", 4), ("vanish", 1), ("pending", 2), ("crowd", 2), ("listed-only", 1), ("selected", 1), ("work", 3), ("work-ends", 3),
          ("clock", 8), ("gate-lost", 4), ("scale-says", 4), ("save-says", 4), ("mover-says", 4), ("service-fails", 1), ("stop-completes", 4), ("db", 1), ("late-answer", 3)]


class Violation(Exception):
    """The owner did something the contract forbids, or does not come to rest; the text says which rule."""


class Probe(suite.World):
    """The suite's world, watching. `owner` is the module under test (the suite's own unless a caller gives another)."""

    def __init__(self, owner=None):
        super().__init__()
        self.owner = owner or suite.owner
        self.bad_save, self.parked_at, self.sent, self.lost_scale, self.begun, self.dying = False, None, {}, False, set(), []
        self.refused_at = None                           # the back number when the service last refused a change of the count
        self.holding = None                              # the receipt the caller holds, as invoke() last left it (for the display)
        self.crowd_stops, self.lag_made, self.stops = False, 0, 0      # a task of the crowd that goes reads as STOPPED a little later, like a replaced one
        self.owed, self.glimpsed = [], []                # S7's own record: the tasks listed while an accepted stop completes; this step's reading
        self.unheard, self.arrived, self.heard = None, None, None      # the true answer of a change not answered in time; that answer once it has come; the operation it was handed in for
        self.claims, self.journalled = {}, set()         # S11's own record: unanswered journalling writes by operation, with their version; every operation a kept state held

    def service(self):
        snap = super().service()
        op = self.state.get("open") or {}
        if op.get("kind") == "scale" and op.get("count") == 0 and op.get("outcome") == "accepted":
            self.glimpsed = [arn for arn in snap["listed"] if arn != self.state.get("task") and arn not in self.owed]
        return snap

    def step_ended(self):
        """What this step's reading listed while an accepted stop completes is owed its STOPPED reading from here on,
        whatever the owner wrote of it, and whether or not its write was confirmed: a seen task is never forgotten."""
        self.owed += self.glimpsed
        self.glimpsed = []

    def replace(self):
        if self.task is not None:
            self.dying.append(self.task["arn"])          # ECS stops the task it replaces; STOPPED is readable a little later
        super().replace()

    def settle_dying(self):
        self.stopped += [arn for arn in self.dying if arn not in self.stopped]
        self.dying = []

    def save(self, version, state):
        old, at = copy.deepcopy(self.state), self.version
        try:
            got = super().save(version, state)
        except suite.owner.Unreadable:
            self.bad_save = True
            self.claim(version, state, at)
            raise
        if got != "ok":
            self.bad_save = True
        if got == "unknown" and self.version == at:      # not answered, and not applied: it may still be on its way
            self.claim(version, state, at)
        if old is not None and self.state != old:        # kept, whatever the answer said
            self.kept(old, self.state)
        return got

    def claim(self, version, state, at):
        """An unanswered write that would journal a NEW change of the task count, conditional on the version the store
        is at: it could still apply. Its operation is the walk's to watch (S11)."""
        op = state.get("open") or {}
        if version == at and op.get("kind") == "scale" and op.get("outcome") == "dispatching" and op.get("id") not in self.journalled:
            self.claims[op["id"]] = version

    def unheld(self, held):
        """S11, asked after every step with what the caller holds now."""
        self.claims = {op: version for op, version in self.claims.items() if version == self.version}      # a version that moved on is dead for good
        for op, version in self.claims.items():
            if (held or {}).get("op") != op:
                raise Violation(f"S11 the write that journals the operation {op} was not answered and can still land (the store is still at version {version}), "
                                "and its caller does not hold the receipt that says it was never sent")

    def stale(self, held, text):
        """A stale answer lets go for good: it is the contract's only for a never-sent receipt of an operation that was
        never in the state. Everything else its caller holds is live."""
        if "stop" in (held or {}):
            raise Violation(f"S7 an observation its caller holds is answered as stale: {text}")
        if (held or {}).get("outcome") != "unsent" or held.get("op") in self.journalled:
            raise Violation(f"S10 a receipt of the task count its caller holds is answered as stale: {text}")

    def kept(self, old, new):
        zero = {"pending": 0, "served": 0}
        if (new.get("open") or {}).get("kind") == "scale":
            self.journalled.add(new["open"]["id"])
        was, now = old.get("wake") or zero, new.get("wake") or zero
        if now["pending"] < was["pending"] or now["served"] < was["served"] or now["served"] > now["pending"]:
            raise Violation(f"S8 the wake's numbers: {was} -> {now}")
        t = self.task
        if new["phase"] == "awake" and old["phase"] in ("opening", "reopening"):
            if not (t and new.get("task") == t["arn"] and new.get("start") == t["start"] and not self.app["closed"]
                    and (self.alb or self.name == ("live", t["address"]))):
                raise Violation(f"S6 awake is written from {old['phase']}: the bound task there {bool(t and new.get('task') == t['arn'])}, "
                                f"its gate closed {self.app['closed']}, the name {self.name}, the load balancer's route {self.alb}")
        if new["phase"] == "asleep" and old["phase"] == "stopping":
            need = ([old["task"]] if old.get("task") else []) + self.owed + self.glimpsed      # the walk's own record, not the owner's
            if t is not None or self.desired != 0 or self.pending or self.crowd or self.lagging or any(arn not in self.stopped for arn in need):
                raise Violation(f"S7 asleep is written: a task there {t is not None}, desired {self.desired}, pending {self.pending}, listed beside it "
                                f"{self.crowd + len(self.lagging)}, not read as stopped {[arn[-4:] for arn in need if arn not in self.stopped]}")
        stop = new.get("open") or {}
        if not (stop.get("kind") == "scale" and stop.get("count") == 0):
            self.owed = []                               # no stop is open: nothing is owed to it
        was = old.get("open") or {}
        if was.get("kind") == "scale" and was.get("outcome") == "unknown" and not (stop.get("id") == was["id"] and stop.get("outcome") == "unknown"):
            self.lost_scale = False                      # its own late answer settled it: accepted, or refused and closed
            if any(d.get("what") == "task count refused" and d.get("op") == was["id"] for d in new.get("done") or []):
                self.refused_at = int(old.get("back_seen") or 0)      # a back intent written while the change had no answer was never taken: it is new
        if new["phase"] == "closing" and old["phase"] == "awake":
            seq = (new.get("cycle") or {}).get("seq")
            if seq in self.begun:
                raise Violation(f"S9 the sleep intent {seq} begins a second time")
            self.begun.add(seq)
        ack = (new.get("done") or [{}])[-1]
        if ack.get("what") == "already asleep" and ack != (old.get("done") or [{}])[-1]:
            seq, wake = ack.get("seq"), old.get("wake") or zero
            due = [why for bad, why in ((old["phase"] != "asleep" or new["phase"] != "asleep", f"from {old['phase']} to {new['phase']}"),
                                        (wake["pending"] > wake["served"], "a wake was due"), (self.want["back"] > int(old.get("back_seen") or 0), "a back intent was new"),
                                        (bool(old.get("goal")), f"a goal was kept ({old.get('goal')})"), (seq != self.want["sleep"], f"the sleep wanted is {self.want['sleep']}"),
                                        (seq in self.begun, "that sleep was begun or acknowledged before"),
                                        (new.get("sleep_seen") != seq or seq <= int(old.get("sleep_seen") or 0), f"sleep_seen {old.get('sleep_seen')} -> {new.get('sleep_seen')}")) if bad]
            if due:
                raise Violation(f"S9 the sleep intent {seq} is acknowledged as already asleep: " + "; ".join(due))
            self.begun.add(seq)

    def external(self, what):
        if self.bad_save:
            raise Violation(f"S5 {what} follows a write of the same call that was not confirmed")

    def gate(self, command):
        self.external("a gate command")
        t = self.task
        if t is None or self.pending or self.crowd or self.lagging or self.selected != t["definition"] or self.desired != 1 or command["task"] != t["arn"]:
            raise Violation(f"S3 a gate command ({command['admission']}) while the service is not settled on that task (pending {self.pending}, "
                            f"desired {self.desired}, its task {'none' if t is None else 'another' if command['task'] != t['arn'] else 'the same'})")
        if not (self.alb or self.name == ("live", t["address"])):
            raise Violation(f"S3 a gate command ({command['admission']}) while the public name does not reach the app (the name {self.name})")
        if command["admission"] == "open" and command["start"] != t["start"]:
            raise Violation("S3 an open with another start id than the process's")
        book = self.sent.setdefault((command["task"], command["start"]), {})
        if command["seq"] not in book:
            waiting = [(seq, kind) for seq, (kind, confirmed) in sorted(book.items()) if not confirmed]
            if len(waiting) > 1 or any(kind == command["admission"] for _, kind in waiting):
                raise Violation(f"S4 a third gate command: {command['admission']} {command['seq']} over unconfirmed {waiting}")
            if any(seq >= command["seq"] for seq in book):
                raise Violation(f"S4 a gate command numbered {command['seq']} at or below an earlier one {sorted(book)}")
            book[command["seq"]] = [command["admission"], False]
        got = super().gate(command)
        if got[0] == "answered" and got[1] == 200 and self.owner.gate_proof(got[2], command) is not None:
            for seq in book:
                if seq <= command["seq"]:
                    book[seq][1] = True                  # confirmed, and with it what it supersedes
        return got

    def scale(self, count):
        self.external(f"a change of the task count to {count}")
        mode = self.scale_mode[0] if self.scale_mode else "ok"
        if mode != "unsent":
            if self.lost_scale:
                raise Violation(f"S2 the task count {count} is sent while an earlier change has no answer")
            if self.refused_at is not None and self.want["back"] <= self.refused_at:
                raise Violation(f"S2 the task count {count} is sent again after the service refused it, with no new back intent")
            t, wrong = self.task, []
            if count == 0:
                if t is None:
                    wrong.append("no task")
                else:
                    wrong += [text for bad, text in ((self.state.get("task") != t["arn"], "the task is not the bound one"), (not self.app["closed"], "its gate is open"),
                                                    (any(self.app["work"].values()), "it has work"),
                                                    (self.pending or self.crowd or self.lagging or self.selected != t["definition"] or self.desired != 1, "the service is not settled")) if bad]
                wrong += [text for bad, text in ((self.name != ("parked", None), "the name is not parked"),
                                                (self.parked_at is None or self.clock < self.parked_at + self.owner.WAIT_SECONDS, "the wait is not over"),
                                                (self.want["back"] > int(self.state.get("back_seen") or 0), "a back intent is waiting")) if bad]
                if wrong:
                    raise Violation("S1 a stop is sent: " + ", ".join(wrong))
            elif t is not None or self.desired != 0 or self.pending or self.crowd or self.lagging:
                raise Violation(f"S2 a start is sent to a service that is not empty: a task {'running' if t else 'absent'}, desired {self.desired}, "
                                f"pending {self.pending}, other running tasks {self.crowd}, listed and not counted {len(self.lagging)}")
        if count == 0 and not self.scale_mode:
            self.stops += 1
            if self.stops % 2 == 1:                      # every other stop, the first one first, takes its time: accepted, and the task runs on
                self.scale_mode.append("slow")
        got = super().scale(count)
        if got[0] == "unknown":
            self.lost_scale = True                       # and what the service really answered, which may still arrive (the late-answer event)
            self.unheard = {"op": (self.state.get("open") or {}).get("id"), "kind": "scale", "outcome": "accepted" if mode == "lost-applied" else "refused", "detail": "its own answer, late"}
        if got[0] == "refused":
            self.refused_at = self.want["back"]
        return got

    def mover(self, want, receipt):
        if want is not None and receipt is None:
            self.external("a step of the name's mover")
        got = super().mover(want, receipt)
        if want is not None and receipt is None and got.get("state") == "done":
            self.parked_at = self.clock if tuple(want) == ("parked", None) else None
        return got


def event(rng, w):
    """Apply one event to the world; what it was, in words."""
    kind = rng.choices([name for name, _ in EVENTS], [weight for _, weight in EVENTS])[0]
    said = ""
    if kind in ("sleep", "wake", "back"):
        w.want[kind] += 1
        w.alb = w.alb or kind == "back"                  # the edge is moved first (the plan's part 5)
    elif kind == "replace":
        if (w.task is not None and (w.desired == 1 or rng.random() < 0.3)) or (w.task is None and w.desired == 1):
            w.replace()
    elif kind == "vanish":                               # gone from the running tasks, and not yet readable as STOPPED:
        if w.task is not None:                           # between two tasks, or in the drain of a stop
            w.dying.append(w.task["arn"])
            w.task = None
    elif kind == "pending":                              # also while no task is wanted: a task that was starting when the stop came
        w.pending = 1 - w.pending
    elif kind == "crowd":                                # more than one running task for a moment: then there is no single task
        w.dying += w.others                              # one that goes is gone from the list, and reads as STOPPED a little later
        w.crowd = 0 if w.crowd else (1 if w.task is not None else 2)
    elif kind == "listed-only":                          # a task the service lists while no count shows it yet; it goes the same way
        w.dying += w.lagging
        w.lag_made += 0 if w.lagging else 1
        w.lagging = [] if w.lagging else [suite.ARN.format(800 + w.lag_made)]
    elif kind == "selected":
        w.selected = "testrobin:67" if w.selected == "testrobin:66" else "testrobin:66"
    elif kind == "work":
        if w.task is not None and not w.app["closed"]:   # work starts only through an open gate
            w.app["work"]["run_tasks"] = 1
    elif kind == "work-ends":
        w.app["work"]["run_tasks"] = 0
    elif kind == "clock":
        said = rng.choice([1, 30, 121, 300])
        w.clock += said
    elif kind == "gate-lost":
        said = rng.choice(["lost-before", "lost-after"])
        w.gate_mode.append(said)
    elif kind == "scale-says":
        said = rng.choices(["unsent", "refused", "slow", "lost-applied", "lost-not-applied"], [4, 2, 4, 1, 1])[0]
        w.scale_mode.append(said)
    elif kind == "save-says":
        said = rng.choice(["unknown-lost", "unknown-kept", "conflict", "raise"])
        w.save_mode.append(said)
    elif kind == "mover-says":
        said = rng.choices(["pending", "retry", "unresolved", "drift", "stopped", "store-unknown", "conflict", "prepared", "sent", "never-sent", "refused", "receipt"],
                           [3, 2, 3, 1, 2, 2, 2, 2, 2, 1, 1, 2])[0]
        w.mover_script.append({"state": "receipt-unsaved", "text": "could not be written", "receipt": dict(RECEIPT)} if said == "receipt" else said)
    elif kind == "service-fails":
        w.service_fails = 1
    elif kind == "stop-completes":
        w.settle_dying()
        if w.desired == 0 and w.task is not None:
            arn = w.task["arn"]
            w.stop_task()
            if rng.random() < 0.4:                       # it reads STOPPED, and the service still lists it for a moment
                w.lagging, said = w.lagging + [arn], "and it is still listed"
    elif kind == "db":
        w.db_ready = not w.db_ready
    elif kind == "late-answer":                          # the request's own answer comes after all; its caller hands it in at the next invocation
        if w.unheard is not None:
            w.arrived, w.unheard = w.unheard, None
    return f"{kind} {said}".strip()


def invoke(w, held, limit=60):
    """One invocation, as the adapter must make it: (the states seen, the receipt still held)."""
    seen = []
    for _ in range(limit):
        w.bad_save = False
        got = w.owner.step(w, receipt=held) if held is not None else w.owner.step(w)
        w.step_ended()
        seen.append(got["state"])
        if got["state"] == "stale":                      # said only of what nothing can apply any more
            w.stale(held, got["text"])
        final = held is not None and got["state"] in ("recorded", "stale")
        w.unheld(None if final else got.get("receipt", held))      # S11, with what the caller holds after this step
        if held is not None:
            if final:
                op = w.state.get("open") or {}
                if got["state"] == "recorded" and held.get("outcome") in ("accepted", "refused") and op.get("id") == held.get("op") and op.get("outcome") in ("dispatching", "unknown"):
                    raise Violation(f"S10 a {held['outcome']} receipt is called recorded while its operation is still recorded as {op['outcome']}")
                held = None
                continue
            w.holding = got.get("receipt", held)
            return seen, w.holding
        if got.get("receipt") is not None:
            held = got["receipt"]
            continue
        if not got["again"]:
            w.holding = held
            return seen, held
    raise Violation(f"L one invocation does not come to rest: {seen[-8:]}")


def rest(w, held, note=None):
    """The world goes quiet and time passes: where the owner comes to rest, or a Violation naming what is owed."""
    w.gate_mode, w.scale_mode, w.save_mode, w.mover_script = [], [], [], []
    w.dying += w.others + w.lagging                      # what goes now reads as STOPPED a little later
    w.service_fails, w.pending, w.crowd, w.lagging, w.selected, w.db_ready = 0, 0, 0, [], "testrobin:66", True
    w.app["work"]["run_tasks"] = 0
    for _ in range(QUIET_INVOCATIONS):
        if w.task is None and w.desired == 1:
            w.replace()                                  # ECS puts the wanted task there
        if w.task is not None and w.desired == 0:
            w.stop_task()                                # and stops what is not wanted
        w.settle_dying()
        if held is None and w.arrived is not None:       # a late answer that has come is handed in; one that has not come stays unheard
            held, w.arrived, w.heard = w.arrived, None, w.arrived["op"]
        seen, held = invoke(w, held)
        if note:
            note(f"quiet: {seen[-3:]}")
        w.clock += 61
    s, op = w.state, w.state.get("open")
    if op and op["kind"] == "scale" and op["outcome"] in ("dispatching", "unknown") and op["id"] == w.heard:
        raise Violation(f"L at rest: the change's own answer came and was handed in, and its operation is still recorded as {op['outcome']}")
    if (op and op["kind"] == "scale" and op["outcome"] in ("dispatching", "unknown")) or s["phase"] == "halted":
        return "blocked"
    wake = s.get("wake") or {"pending": 0, "served": 0}
    owed = [text for bad, text in ((s["phase"] not in ("awake", "asleep"), f"it rests in {s['phase']}"),
                                   (bool(op) or bool(s.get("held")) or held is not None, "an operation or a receipt is open"),
                                   (wake["pending"] != wake["served"], "a wake is pending"), (w.want["back"] > int(s.get("back_seen") or 0), "a back intent is not taken"),
                                   (bool(s.get("goal")), f"a goal is kept ({s.get('goal')})"),
                                   (w.want["sleep"] > int(s.get("sleep_seen") or 0), "a sleep intent is not consumed"),
                                   (s["phase"] == "awake" and (w.task is None or w.app["closed"] or s.get("task") != w.task["arn"]), "awake, and the app is not open on the bound task")) if bad]
    if owed:
        raise Violation("L at rest: " + "; ".join(owed))
    return s["phase"]


def one(seed, owner=None, show=None):
    """One sequence: ("awake" | "asleep" | "blocked" | "VIOLATION <rule and text>", its trace). `show(world, held, text)`
    is called after every event and invocation."""
    rng, w, held, trace = random.Random(seed), Probe(owner), None, []

    def note(text):
        trace.append(text)
        if show:
            show(w, w.holding, text)                     # what invoke() last left, in the quiet part too
    try:
        for _ in range(rng.randint(4, 28)):
            for _ in range(rng.choice([0, 1, 1, 2, 3])):
                note("event: " + event(rng, w))
            if held is None and w.arrived is not None:   # a late answer is a receipt like any other: handed in before anything else
                held, w.arrived, w.heard = w.arrived, None, w.arrived["op"]
            seen, held = invoke(w, held)
            note(f"invoked: {seen[-4:]}")
        note("the world goes quiet")
        return rest(w, held, note), trace
    except Violation as found:
        note(f"VIOLATION {found}")
        return f"VIOLATION {found}", trace


def walk(seeds, owner=None):
    """(how the sequences ended, by kind; each kind of violation with the seed, text and trace of its shortest sequence)."""
    ends, kinds = {}, {}
    for seed in seeds:
        end, trace = one(seed, owner)
        key = end.split(":")[0] if end.startswith("VIOLATION") else end
        ends[key] = ends.get(key, 0) + 1
        if end.startswith("VIOLATION") and (key not in kinds or len(trace) < len(kinds[key][2])):
            kinds[key] = (seed, end, trace)
    return ends, kinds


def replay(seed, owner=None, out=print):
    def show(w, held, text):
        s, t, op = w.state, w.task, w.state.get("open")
        doing = op and (op["kind"], op.get("outcome") or [c["seq"] for c in op["commands"]])
        out(f"{text[:58]:<58} | phase {s['phase']:<10} task {t['arn'][-2:] if t else '--'} bound {str(s.get('task'))[-2:]} desired {w.desired} pending {w.pending} crowd {w.crowd} "
            f"listed-only {len(w.lagging)} owed {[a[-2:] for a in w.owed]} "
            f"closed {int(w.app['closed'])} name {w.name[0]} alb {int(w.alb)} open {doing} goal {s.get('goal')} affected {[a[-2:] for a in s.get('affected') or []]} "
            f"stopped {[a[-2:] for a in w.stopped]} wanted {w.want} holding {held is not None}")
    end, _ = one(seed, owner, show)
    out(f"seed {seed}: {end}")
    return end


def main(argv):
    if argv[:1] == ["--replay"] and len(argv) == 2 and argv[1].isdigit():
        return 1 if replay(int(argv[1])).startswith("VIOLATION") else 0
    if len(argv) > 2 or not all(a.isdigit() for a in argv):
        print("usage: owner_walk.py [RUNS [FIRST_SEED]] | --replay SEED", file=sys.stderr)
        return 2
    runs, first = int(argv[0]) if argv else 20000, int(argv[1]) if len(argv) > 1 else 0
    ends, kinds = walk(range(first, first + runs))
    for key, (seed, end, trace) in sorted(kinds.items()):
        print(f"\n=== seed {seed}: {end}")
        print("\n".join(trace[-40:]))
    print("\nENDS: " + ", ".join(f"{key}: {n}" for key, n in sorted(ends.items(), key=lambda kv: -kv[1])))
    print(f"sequences {runs} from seed {first}; kinds of violation {len(kinds)}")
    return 1 if kinds else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
