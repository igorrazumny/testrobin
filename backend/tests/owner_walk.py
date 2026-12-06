"""REQ-594 step 6 part 4 (b): a random walk over the lifecycle's owner (deploy/aws/lifecycle/owner.py), an offline
testing tool (TC-REQ-594-79). It starts no process and opens no connection: the owner has no I/O of its own, and the
world is the owner suite's own (backend/tests/test_req594_owner.py's World).

Why it exists: a list of deliberate faults shows that every guard that EXISTS has a case; it cannot show a guard that
is missing. On 2026-12-02 two clean fault runs had left three such gaps; this walk found two of
them in seconds (the third needs somebody else changing the task count, which the walk does not do).

What it does: from a seed it draws a sequence of events (operators' sleep intents, visitors' wakes, the edge tool's
route intents by the owner's contract 4b v .18 (a leave; the tool's next step: the back once the witness is current,
after it moved the edge to the load balancer, a direct, and a commit of the owner's token after it moved the edge to
the origin; a retry of a halted leave; and stray intents the owner must refuse: of the old form, another generation
or another epoch, and a back without its witness), a replaced task, a task gone, a pending task, a second running
task and a task that is listed while no count shows it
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
    over, under route direct with no route work, and no leave waiting that the owner must latch (I4, I7, I8, I9; 4b
    rules 1 and 4)
 S2 no change of the task count while an earlier one has no answer; none again after the service refused one, unless
    a leave or a retry that can take the halt up came that the owner had not read when the refusal was recorded (4b,
    v .17: a halt ends its goal; under leaving only a retry takes it up, elsewhere a leave); a start only to a
    service that is positively empty: no task listed, none running, none pending, none wanted (I3, sections 4a.3 and
    4a.4; the adapter's contract, section 12.1)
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
    at most once and never begun as well: only while asleep, for the sleep wanted, with no wake due, no new leave
    and no goal kept in the state the step read (section 5; section 4, v .14)
 S10 when the owner answers "recorded" for a TERMINAL receipt of the task count (accepted, refused), the state it leaves
    holds that answer or a settled one: never an unanswered entry with the same id (I3, section 4a.1). And a receipt of
    the task count that its caller holds is answered "stale" only when it says "never sent" of an operation that was
    never in the state, by the walk's own record of every state kept
 S11 while the write that journals a change of the task count has no answer and could still apply (the store is still
    at the version it was conditional on), the caller holds that operation's never-sent receipt: the owner lets go of
    what it knows only behind a closing or a fence that moved the version (I3, trace 34). The walk does not deliver
    such a write late; it asks, after every step, that none could still land unheld
 S12 a sleep begins (closing is written from awake) only under route direct with no route work (4b, rule 1)
 S13 the route changes only as 4b says, and its generation never goes back: leaving only by the latch of the leave
    the owner read (route_gen + 1, its leaving, work and goal); alb from leaving only by a back that names the CURRENT
    witness (route_gen + 1); a token only at the awake that ends a way up whose work was pinned to this generation and
    epoch, for the process bound then, while the world's name is live for its address by the evidence it carries;
    direct only from prepared, at the awake of a commit's pinned work, with the token unchanged; a retry only from a
    definitive halt under leaving with no goal (rules 2 to 6, 8 and 9). An awake that ends a way up under prepared or
    direct with no route work keeps a token of the bound process, never an old one (v .19)
 S14 the witness `left` is written only at the awake that ends a way up, for the leave the walk saw LATCHED in this
    generation (a later leave only seen never becomes its identity) and the process bound then, while the world's name
    is live for its address by the evidence it carries, also while the public route is the load balancer's (v .19); an
    awake that ends a way up under leaving with no route work has that witness; back_done only at such an awake, from
    the back goal's own pin (rules 4 to 6)
 L  at rest, with the world quiet, the owner is awake or asleep with nothing owed (a sleep intent left unconsumed is
    owed in both: asleep acknowledges it, v .14; the latest route intent is seen by its kind's watermark, but for a
    direct that waits under leaving), or blocked for a stated reason (an unanswered change of the task count whose
    own answer never came, or halted)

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
EVENTS = [("sleep", 5), ("wake", 4), ("leave", 2), ("edge", 5), ("retry", 1), ("stray", 1), ("replace", 4), ("vanish", 1), ("pending", 2), ("crowd", 2), ("listed-only", 1),
          ("selected", 1), ("work", 3), ("work-ends", 3), ("clock", 8), ("gate-lost", 4), ("scale-says", 4), ("save-says", 4), ("mover-says", 4), ("service-fails", 1),
          ("stop-completes", 4), ("db", 1), ("late-answer", 3)]
ROUTE_MARKS = ("direct_seen", "commit_seen", "leave_seen", "back_seen", "retry_seen")


def route_read(state):
    """The highest route intent the owner has read, by its watermarks: every intent the walk writes has a higher
    sequence than the ones before it, as intent#live's do."""
    return max(int(state.get(mark) or 0) for mark in ROUTE_MARKS)


def refusal(state):
    """What the owner had read when a refusal of the task count was recorded, and which intents can take that halt up
    (4b, v .17): under leaving only a retry, elsewhere a leave too."""
    return route_read(state), ("retry",) if state.get("route") == "leaving" else ("leave", "retry")


class Violation(Exception):
    """The owner did something the contract forbids, or does not come to rest; the text says which rule."""


class Probe(suite.World):
    """The suite's world, watching. `owner` is the module under test (the suite's own unless a caller gives another)."""

    def __init__(self, owner=None):
        super().__init__()
        self.owner = owner or suite.owner
        self.bad_save, self.parked_at, self.sent, self.lost_scale, self.begun, self.dying = False, None, {}, False, set(), []
        self.refused_at = None                           # (the route intents read, the kinds that can take the halt up) when the service last refused a change of the count
        self.route_seq, self.takers, self.latched = 0, [], None      # the edge tool's sequence; (kind, seq) of every leave and retry that can take a halt up; (L, gen) latched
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
                self.refused_at = refusal(old)           # what the owner had read when its late refusal was recorded
        if new["phase"] == "closing" and old["phase"] == "awake":
            seq = (new.get("cycle") or {}).get("seq")
            if seq in self.begun:
                raise Violation(f"S9 the sleep intent {seq} begins a second time")
            if new.get("route") != "direct" or new.get("route_work"):
                raise Violation(f"S12 the sleep intent {seq} begins under route {new.get('route')} with route work {new.get('route_work')}")
            self.begun.add(seq)
        self.routed(old, new)
        ack = (new.get("done") or [{}])[-1]
        if ack.get("what") == "already asleep" and ack != (old.get("done") or [{}])[-1]:
            seq, wake = ack.get("seq"), old.get("wake") or zero
            due = [why for bad, why in ((old["phase"] != "asleep" or new["phase"] != "asleep", f"from {old['phase']} to {new['phase']}"),
                                        (wake["pending"] > wake["served"], "a wake was due"), (self.new_leave(old), "a leave was new"),
                                        (bool(old.get("goal")), f"a goal was kept ({old.get('goal')})"), (seq != self.want["sleep"], f"the sleep wanted is {self.want['sleep']}"),
                                        (seq in self.begun, "that sleep was begun or acknowledged before"),
                                        (new.get("sleep_seen") != seq or seq <= int(old.get("sleep_seen") or 0), f"sleep_seen {old.get('sleep_seen')} -> {new.get('sleep_seen')}")) if bad]
            if due:
                raise Violation(f"S9 the sleep intent {seq} is acknowledged as already asleep: " + "; ".join(due))
            self.begun.add(seq)

    def new_leave(self, s):
        """A leave the owner must latch at its next reading (rule 4): of the new form, the owner's epoch and generation,
        above leave_seen, and the owner not under leaving (where a later leave is only seen)."""
        r = self.want.get("route") or {}
        return (r.get("kind") == "leave" and not r.get("old") and r["seq"] > int(s.get("leave_seen") or 0) and s.get("route") != "leaving"
                and (r.get("epoch"), r.get("gen")) == (s.get("epoch"), int(s.get("route_gen") or 0)))

    def routed(self, old, new):
        """S13 and S14: the route's transitions and its witnesses, by the intent the step read and the walk's record."""
        r0, r1 = old.get("route", "alb"), new.get("route", "alb")
        g0, g1 = int(old.get("route_gen") or 0), int(new.get("route_gen") or 0)
        want, epoch, work = self.want.get("route") or {}, new.get("epoch"), old.get("route_work") or {}
        ends = old["phase"] == "opening" and new["phase"] == "awake"          # the awake that ends a way up
        process, pinned = (new.get("task"), new.get("start")), (work.get("gen"), work.get("epoch")) == (g0, old.get("epoch"))
        token, leaving, left = new.get("prepared") or {}, new.get("leaving") or {}, old.get("left") or {}
        whole = tuple(new.get(key) for key in ("task", "start", "definition", "address"))
        names = lambda proof: tuple(proof.get(key) for key in ("task", "start", "definition", "address")) == whole      # noqa: E731  the bound process
        current = {key: self.evidence(self.name)[key] for key in ("revision", "claim", "id")}
        live = lambda proof: self.name == ("live", proof.get("address")) and proof.get("name") == current               # noqa: E731  v .19: by that very evidence
        up = new["phase"] == "awake" and old["phase"] in ("opening", "reopening")                                        # an awake that ends a way up
        if g1 < g0:
            raise Violation(f"S13 the route's generation goes back: {g0} -> {g1}")
        if (r1, g1) != (r0, g0):
            if (r1 == "leaving" and g1 == g0 + 1 and want.get("kind") == "leave" and leaving.get("seq") == want.get("seq") == new.get("leave_seen")
                    and (leaving.get("gen"), leaving.get("epoch"), leaving.get("retry")) == (g1, epoch, 0)
                    and new.get("route_work") == {"purpose": "leave", "seq": want["seq"], "gen": g1, "epoch": epoch}):
                self.latched = (want["seq"], g1)
            elif not ((r0 == "leaving" and r1 == "alb" and g1 == g0 + 1 and want.get("kind") == "back" and want.get("leave") == left.get("seq")
                       and (left.get("seq"), left.get("gen"), left.get("epoch")) == ((old.get("leaving") or {}).get("seq"), g0, old.get("epoch")))
                      or (r0 == "prepared" and r1 == "direct" and g1 == g0 and ends and work.get("purpose") == "commit" and pinned
                          and new.get("prepared") == old.get("prepared") and (token.get("task"), token.get("start")) == process)
                      or (r0 == "alb" and r1 == "prepared" and g1 == g0 and ends and work.get("purpose") == "prepare" and pinned)):
                raise Violation(f"S13 the route changes from {r0} (generation {g0}) to {r1} (generation {g1}) outside 4b's rules; the intent read: {want}")
        if new.get("prepared") is not None and new.get("prepared") != old.get("prepared"):
            if not (ends and work.get("purpose") in ("prepare", "reprepare", "reprepare-direct") and pinned and r1 in ("prepared", "direct")
                    and (token.get("task"), token.get("start"), token.get("gen"), token.get("epoch")) == (*process, g1, epoch)):
                raise Violation(f"S13 a token is set outside the awake that ends a pinned preparation: {r0} -> {r1}, the work {work}")
            if not (names(token) and live(token)):
                raise Violation(f"S13 a token is set without the name live for the bound process by its evidence: the token {token}, the name {self.name} at revision {current['revision']}")
        if up and r1 in ("prepared", "direct") and not new.get("route_work") and not (token and names(token)):
            raise Violation(f"S13 the awake that ends a way up under route {r1} with no route work keeps no token of the bound process: {token or None}")
        if r0 == r1 == "leaving" and leaving.get("retry") != (old.get("leaving") or {}).get("retry"):
            if not (old["phase"] == "halted" and old.get("halt") and not old.get("goal") and want.get("kind") == "retry" and want.get("seq") == leaving.get("retry")
                    and want.get("leave") == (old.get("leaving") or {}).get("seq")):
                raise Violation(f"S13 a retry is taken ({(old.get('leaving') or {}).get('retry')} -> {leaving.get('retry')}) outside a definitive halt under leaving with no goal")
        witness = new.get("left")
        if witness is not None and witness != old.get("left"):
            if not (ends and r1 == "leaving" and self.latched == (witness.get("seq"), witness.get("gen")) == (witness.get("seq"), g1)
                    and (witness.get("task"), witness.get("start")) == process):
                raise Violation(f"S14 the witness of leave {witness.get('seq')} (generation {witness.get('gen')}) is written outside the awake of the leave latched {self.latched}")
            if not (names(witness) and live(witness)):                   # also while the public route is still the load balancer's
                raise Violation(f"S14 the witness of leave {witness.get('seq')} is written without the name live for the bound process by its evidence: {witness}, the name {self.name}")
        if up and r1 == "leaving" and not new.get("route_work") and not (witness and names(witness) and self.name == ("live", witness.get("address"))):
            raise Violation(f"S14 the awake that ends a way up under leaving with no route work has no witness of the bound process with the name live for it: {witness}, the name {self.name}")
        done, goal = new.get("back_done"), old.get("goal") or {}
        if done is not None and done != old.get("back_done"):
            if not (ends and r1 == "alb" and goal.get("kind") == "back" and (done.get("seq"), done.get("gen"), done.get("epoch")) == (goal.get("seq"), goal.get("gen"), goal.get("epoch"))
                    and (done.get("task"), done.get("start")) == process):
                raise Violation(f"S14 back_done {done.get('seq')} is written outside the awake that ends its own back goal ({goal})")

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
            if self.refused_at is not None:
                read, kinds = self.refused_at
                if not any(kind in kinds and seq > read for kind, seq in self.takers):
                    raise Violation(f"S2 the task count {count} is sent again after the service refused it, with no new {' or '.join(kinds)} that can take it up")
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
                                                (self.state.get("route") != "direct" or bool(self.state.get("route_work")), f"the route is {self.state.get('route')} (rule 1)"),
                                                (self.new_leave(self.state), "a leave is waiting")) if bad]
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
            self.refused_at = refusal(self.state)        # this step read the latest route intent before it sent the change
        return got

    def intent(self, kind, gen=None, epoch="e1", old=False, **more):
        """The edge tool's route intent: only the latest is in the item (D3). A leave or a retry that can take a halt up
        (of the owner's epoch and generation; a retry for the leave under way) is the walk's record for S2."""
        self.route_seq += 1
        s, seq = self.state, self.route_seq
        current = int(s.get("route_gen") or 0)
        self.want["route"] = {"kind": kind, "seq": seq, "old": True} if old else \
            {"kind": kind, "seq": seq, "epoch": epoch, "gen": current if gen is None else gen, "old": False, **more}
        good = not old and epoch == s.get("epoch") and (gen is None or gen == current)
        if good and (kind == "leave" or (kind == "retry" and s.get("route") == "leaving" and more.get("leave") == (s.get("leaving") or {}).get("seq"))):
            self.takers.append((kind, seq))
        return f"{kind} {seq}" + ("" if good else " (old form)" if old else f" (epoch {epoch}, generation {gen})")

    def edge(self, rng):
        """The edge tool's next step, by what it reads of the owner (4b, rule 7; the edge tool's contract)."""
        s = self.state
        at, left, leaving = s.get("route"), s.get("left") or {}, s.get("leaving") or {}
        if at == "leaving":
            if (left.get("seq"), left.get("gen"), left.get("epoch")) == (leaving.get("seq"), s.get("route_gen"), s.get("epoch")) and left:
                self.alb = True                          # the edge is moved back to the load balancer first, then the back is written
                return "edge: " + self.intent("back", leave=left["seq"])
            if rng.random() < 0.3:                       # a tool that does not wait for the witness: the owner must refuse its back
                return "edge: " + self.intent("back", leave=leaving.get("seq")) + " without a witness"
            return "edge: pending, no current witness"
        if at == "alb":
            return "edge: " + self.intent("direct")
        if at == "prepared" and s.get("prepared") and not s.get("route_work"):
            self.alb = False                             # the token validated, the edge is moved to the origin, then the commit is written
            token = copy.deepcopy(s["prepared"])
            return "edge: " + self.intent("commit", token=token, **{"for": token["seq"]})
        return f"edge: nothing to do under route {at}"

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
    if kind in ("sleep", "wake"):
        w.want[kind] += 1
    elif kind == "leave":                                # the edge tool's --to-alb begins with a leave of the generation it reads
        said = w.intent("leave")
    elif kind == "edge":
        said = w.edge(rng)
    elif kind == "retry":                                # --to-alb --retry: for the leave under way, also when there is no halt to take up
        said = w.intent("retry", leave=(w.state.get("leaving") or {}).get("seq") or int(w.state.get("leave_seen") or 0) or 1)
    elif kind == "stray":                                # an intent the owner must refuse: of the old form, another generation or epoch
        what, how = rng.choice(["leave", "back", "retry", "direct", "commit"]), rng.choice(["old", "gen", "epoch"])
        current = int(w.state.get("route_gen") or 0)
        more = {"leave": int(w.state.get("leave_seen") or 0) or 1} if what in ("back", "retry") else {"token": w.state.get("prepared"), "for": 1} if what == "commit" else {}
        said = w.intent(what, old=how == "old", gen=current + 1 if how == "gen" else None, epoch="e0" if how == "epoch" else "e1", **more)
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
    if (op and op["kind"] == "scale" and op["outcome"] in ("dispatching", "unknown")) or (s["phase"] == "halted" and not s.get("goal")):
        return "blocked"                                 # halted WITH a goal is not blocked: a taken retry's way up is owed (rule 9)
    wake, route = s.get("wake") or {"pending": 0, "served": 0}, w.want.get("route")
    unseen = route is not None and route["seq"] > int(s.get(w.owner.WATERMARKS[route["kind"]]) or 0) \
        and not (route["kind"] == "direct" and not route["old"] and s.get("route") == "leaving")      # a direct waits under leaving (rule 2)
    owed = [text for bad, text in ((s["phase"] not in ("awake", "asleep"), f"it rests in {s['phase']}"),
                                   (bool(op) or bool(s.get("held")) or held is not None, "an operation or a receipt is open"),
                                   (wake["pending"] != wake["served"], "a wake is pending"), (unseen, f"the route intent {route} is not seen"),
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
        s = w.state
        if s["phase"] == "halted" and s.get("route") == "leaving" and not s.get("goal"):      # the edge tool says PENDING with the halt's
            note("event: " + w.intent("retry", leave=s["leaving"]["seq"]))                     # reason, and its --retry is run once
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
            f"closed {int(w.app['closed'])} name {w.name[0]} alb {int(w.alb)} route {s.get('route')}/{s.get('route_gen')} open {doing} goal {s.get('goal')} "
            f"affected {[a[-2:] for a in s.get('affected') or []]} "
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
