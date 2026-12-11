"""REQ-594 step 6 part 5: the edge tool's executor: the frame every route command runs in, and the return leg (the
contract's sections 8, 8a and 9: --to-alb, --to-alb --retry, --to-alb --without-owner). Its contract is
the step 6 edge route design (v .5) with its code design v3 (section 7); the pieces it uses
(the lock, the record, the coordinator, the handoffs, the request groups, the preflights, the owner's decisions) are
edge_route.py's, and the command line with --to-origin's leg (section 7) is edge_commands.py.

An executor runs ONE operation of this machine, one action per pass, each pass reading again what it acts on. Every
bound is checked before each read and each external request, nested ones included (route.bound and route.bounded,
v .5), and no wait begins that would end at or after it: the owner is read every 3 s for at most 12 minutes at a time,
CloudFront every 10 s for at most 900 s. At a bound the run ends PENDING, naming what it waits for and the command that
resumes it.
Two readings beside the contract's words:
- a start that fails under a FRESH claim (no handoff, no request group) ends that claim by the conditional write --cancel
  makes; the same start is read before the claim, so normally nothing is written at all;
- after each delivered handoff the owner is nudged once, best effort, as make sleep and make wake do.
Standard library only; every AWS call goes through edge_route's entries (origin.py's aws_ and once, commands' guard).
"""
import hashlib
import importlib.util
import json
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


route = _load("edge_route_for_executor", HERE / "edge_route.py")
shapes, edge_check = route.shapes, route.edge_check
Refused, Unreadable, Busy = route.Refused, route.Unreadable, route.Busy
WATCH_EVERY, WATCH_SECONDS = route.commands.WATCH_EVERY, route.commands.WATCH_SECONDS      # 3 s, 12 minutes
DEPLOY_EVERY, DEPLOY_SECONDS = 10, 900


class Pending(Exception):
    """The operation stands, and the command named resumes it: exit 2."""


class Wait(Exception):
    """A check before a send that does not hold NOW and may hold later: the pass waits."""


def owner_module():
    return route.commands.lifecycle_modules()[1]


def stops():
    """Every exception that ends a run as refused or unreadable (the modules are loaded apart, each with its classes)."""
    return tuple({Refused, Unreadable, Busy, owner_module().Unreadable, route.origin_.served_.Refused, route.commands.Stop})


class Run:
    """One executor's run: who runs it, its clocks, how it waits and speaks, and the command that resumes its operation."""

    def __init__(self, by, clock=time.time, steady=time.monotonic, wait=time.sleep, out=route.say):
        self.by, self.clock, self.steady, self.wait, self.out = by, clock, steady, wait, out
        self.resume = None

    def pending(self, why):
        return Pending(why + (f"; resume: {self.resume}" if self.resume else ""))

    def until(self, what, probe, every=WATCH_EVERY, seconds=WATCH_SECONDS):
        """probe() -> (value, line): the value once what is awaited holds, else None and what is read now. The bound is
        checked before each read and each request, the probe's nested ones included (route.bound), and no wait begins
        that would end at or after it. PENDING at the bound."""
        deadline, line, said = self.steady() + seconds, "nothing was read", None
        try:
            with route.bound(deadline, self.steady, what):
                while self.steady() < deadline:
                    value, line = probe()
                    if value is not None:
                        return value
                    if line != said:
                        self.out(line)
                        said = line
                    if self.steady() + every >= deadline:
                        break
                    self.wait(every)
        except route.Bound:
            raise self.pending(f"{what}, not within {seconds} s (nothing more was read or asked after its bound): {line}") from None
        raise self.pending(f"{what}, not within {seconds} s: {line}")

    def bounded(self, seconds, what):
        """A stage of its own with a bound (route.bound): a validation's reads, for one."""
        return route.bound(self.steady() + seconds, self.steady, what)


# --- what is read ------------------------------------------------------------------------------------------------

def read_owner():
    """(state, its route reading) of the owner; (None, None) when no owner is active; Unreadable says why not."""
    route.bounded()
    _, state = route.owner_state()
    if state is None:
        return None, None
    owner = owner_module()
    try:
        return state, owner.route_state(state)
    except owner.Unreadable as bad:
        raise Unreadable(f"the owner's route is not of its form ({bad})") from None


def said(state, r):
    if state is None:
        return "no owner is active"
    work = r["route_work"]
    return (f"phase {state.get('phase')}, route {r['route']} (generation {r['route_gen']})" + (f", route work {work['purpose']} {work['seq']}" if work else "")
            + (f": {state.get('why')}" if state.get("why") else ""))


def edge(distribution):
    """(shape, status, ETag) of the distribution, from one reading, by the binding's profile (v .6)."""
    route.bounded()
    status, etag, config = route.dist_read(distribution)
    return route.dist_shape(config), status, etag


def can_take_direct(state, r):
    """Why the owner cannot take a direct now (its rule 2: awake at route alb or prepared, no route work, nothing open,
    carried or owed); None when it can."""
    if state is None:
        return "no owner is active (make owner ARGS=--status)"
    if state.get("phase") != "awake" or r["route"] not in ("alb", "prepared") or r["route_work"] is not None:
        return f"the owner cannot take a direct now: {said(state, r)}"
    if state.get("goal") or state.get("open") or state.get("carried"):
        return f"the owner cannot take a direct now: something is open, carried or owed ({said(state, r)})"
    return None


def quiet_alb(state, r):
    """The owner's quiet alb of its rule 4: awake at route alb, no route work, no goal, nothing open or carried, no leaving."""
    return (state is not None and state.get("phase") == "awake" and r["route"] == "alb" and r["route_work"] is None and not state.get("goal")
            and not state.get("open") and not state.get("carried") and r["leaving"] is None)


def blocked_now():
    """Why the owner cannot take a leave now (section 9), as read; None when it can."""
    try:
        _, state = route.owner_state()
    except Unreadable as bad:
        return f"no readable owner ({bad})"
    if state is None:
        return "no owner is active"
    op = state.get("open") if isinstance(state.get("open"), dict) else {}
    if state.get("phase") == "unresolved" and op.get("kind") == "scale" and op.get("outcome") in ("dispatching", "unknown"):
        return f"the owner's change of the task count to {op.get('count')} has an unknown outcome ({op.get('outcome')}): its barrier holds"
    return None


def latest_intent():
    live = route._item(route.commands.LIVE_ITEM) or {}
    return live.get("seq") if route._whole(live.get("seq")) else None


def last(op, kind):
    """The latest delivered handoff of `kind` in the coordinator's history, or None."""
    found = [h for h in op.item.get("handoffs") or [] if isinstance(h, dict) and h.get("kind") == kind]
    return found[-1] if found else None


def present(run, distribution):
    """The present state, read now and said apart from any history (back_done, the token's name evidence)."""
    try:
        state, r = read_owner()
        run.out("the owner now: " + (said(state, r) + f"; bound task ...{str(state.get('task'))[-8:]}, start {state.get('start')}" if state else "not active"))
    except stops() as bad:
        run.out(f"the owner now: UNREADABLE ({bad})")
    try:
        shape, status, etag = edge(distribution)
        run.out(f"the distribution now: the {shape} shape, {status}, ETag {etag}")
    except stops() as bad:
        run.out(f"the distribution now: UNREADABLE ({bad})")


def finish(run, op, distribution, what, allowed):
    """The operation's one terminal transition, done; then the present state."""
    done(run, op, allowed)
    run.out(f"DONE: {what}")
    present(run, distribution)
    return 0


def done(run, op, allowed):
    """The terminal done. A rehearsal's done on its RETURN leg (phase alb, adopted or not, or a fresh --to-alb's no-op)
    clears the inhibitor in the same transaction when the owner reads a quiet alb NOW (v .6, section 12.3), with the id
    that set it; every other done (a rehearsal --to-origin's, whose owner is at route direct) leaves it as it is."""
    returning = op.item.get("phase") == "alb" or (op.item.get("phase") == "claimed" and op.item.get("direction") == "alb")
    if "rehearsal" not in (op.item.get("bound") or {}) or not returning:
        route.change(op, "done", run.clock(), allowed)
        return

    def quiet():
        try:
            return quiet_alb(*read_owner())
        except stops():
            return False
    if route.done_clearing(op, run.clock(), allowed, quiet):
        run.out("the inhibitor is CLEARED with this done (the owner at a quiet alb): make sleep is allowed again")
    else:
        run.out("the inhibitor stays SET: the owner is not at a quiet alb now; make setup-edge ARGS=\"--to-alb --rehearsal\" at a quiet alb clears it")


def instruct(args, op=None):
    """A command this tool prints for the operator, selecting the binding it is about (section 12.7, v .7): with
    --rehearsal exactly when the operation's own binding is a rehearsal's (wherever an operation is known), otherwise
    when this run's profile is one. Every emitted command, parsed again by the tool's own parser, selects that binding."""
    bound = op.item.get("bound") if op is not None else None
    rehearsal = bound.get("rehearsal") is not None if isinstance(bound, dict) else route.profile().rehearsal is not None
    return f"make setup-edge ARGS=\"{args}{' --rehearsal' if rehearsal else ''}\""


def no_owner_way(ident, op=None):
    """The way on when no owner is active: production's --without-owner with approval; a rehearsal has none (section
    12.2 refuses --without-owner with it): it waits for an active owner, and its own return is named."""
    bound = op.item.get("bound") if op is not None else None
    if (bound.get("rehearsal") is not None) if isinstance(bound, dict) else route.profile().rehearsal is not None:
        return "a rehearsal never goes without the owner: once an owner is active, " + instruct("--to-alb" + ("" if ident == "new" else f" --id {ident}"), op)
    return f"with approval: make setup-edge ARGS=\"--to-alb --without-owner {ident} --approved '<reference>'\""


# --- what is done ------------------------------------------------------------------------------------------------

def uncertain(run, op, unsure):
    """Section 12.7 (v .8, v .9): while a handoff of a REHEARSAL operation stays without a known outcome, the command ends
    PENDING with the resume or retry command of that operation and binding; its payload and frozen transaction are kept
    and settled first by it. Production's result is unchanged; a definitive refusal (Refused, Busy, Fenced) never comes here."""
    if (op.item.get("bound") or {}).get("rehearsal") is None:
        return unsure
    return run.pending(f"a handoff of rehearsal operation {op.ident} stays without a known outcome ({unsure}); its frozen transaction is kept and is settled first")


def deliver(run, op, kind, epoch, gen, token=None, leave=None, at_seq=None):
    try:
        seq = route.handoff(op, kind, epoch, gen, run.clock(), run.by, (op.item["phase"],), token=token, leave=leave, at_seq=at_seq)
    except Unreadable as unsure:
        raise uncertain(run, op, unsure) from None
    run.out(f"handed to the owner: {kind} {seq} (epoch {epoch}, generation {gen})")
    route.bounded()                         # a request of its own (v .5)
    route.commands.nudge()                  # a hint, best effort: otherwise the owner reads it at its next scheduled run
    return seq


def settle(run, op, sendable):
    """Every handoff of the record that the coordinator does not hold, resolved before anything is sent (contract
    section 3, v .5): delivered; fenced or void (recorded and never sent again: a stage that still needs its intent
    issues a fresh one); or live: one of `sendable` is sent again exactly as frozen, the SAME payload with the SAME
    receipt. One of the other direction (the adopting phase write fences it) is only read: settling it never sends it."""
    for logical in route.pending_handoffs(op):
        kind = logical["kind"]
        if kind not in sendable:
            try:
                state, _ = route.resolve(op, logical)
            except Unreadable as unsure:
                raise uncertain(run, op, unsure) from None
            if state == "live":
                raise uncertain(run, op, Unreadable(f"the {kind} handoff {logical['receipt']} is unresolved at the coordinator's version {op.version}: run the same command again"))
            run.out(f"the {kind} handoff of the other direction is {state}" + ("" if state == "delivered" else ": the coordinator is past every attempt of it, and it is never sent again"))
            continue
        try:
            seq = route.handoff(op, None, None, None, None, None, (op.item["phase"],), logical=logical)
        except route.Fenced as fenced:
            run.out(f"{fenced}; a stage that still needs it issues a fresh one")
            continue
        except route.Moved as moved:        # a rehearsal's direct, tied to its admission's sequence (section 12.7): closed, never rebuilt
            run.out(str(moved))
            continue
        except Unreadable as unsure:
            raise uncertain(run, op, unsure) from None
        run.out(f"the {kind} {seq} is delivered: its interrupted handoff, settled as it was")
        route.bounded()
        route.commands.nudge()


def cloudfront(run, op, distribution, wanted, before_send=None, settle_only=False):
    """Passes of edge_route.move toward `wanted` until it is there, Deployed, with every group of the record closed (or,
    settle_only, until no group is open). A pass that acted goes on at once; one that waits reads again in 10 s, for at
    most 900 s; a check before a send that says Wait waits too. The bound holds for every read and request of a pass,
    its check before a send, the group's authorization and its send included (route.bound)."""
    deadline, said_ = run.steady() + DEPLOY_SECONDS, "nothing was read"
    try:
        with route.bound(deadline, run.steady, f"the distribution toward the {wanted} shape"):
            while run.steady() < deadline:
                try:
                    state, text = route.move(op, distribution, wanted, run.clock(), before_send, settle_only)
                except Wait as wait:
                    state, text = "pending", str(wait)
                if state in ("done", "settled"):
                    return text
                if text != said_:
                    run.out(text)
                    said_ = text
                if state == "progress":
                    continue
                if run.steady() + DEPLOY_EVERY >= deadline:
                    break
                run.wait(DEPLOY_EVERY)
    except route.Bound:
        raise run.pending(f"the distribution toward the {wanted} shape, not within {DEPLOY_SECONDS} s (nothing more was read, authorized "
                          f"or sent after its bound): {said_}") from None
    raise run.pending(f"the distribution toward the {wanted} shape, not within {DEPLOY_SECONDS} s: {said_}")


def begin(run, direction, start, distribution, bound):
    """A fresh operation (contract section 2): its start is read before the claim, so a failed one normally writes
    nothing, and again under the claim. A no-op ends by its own terminal transition (done); a start that fails under the
    FRESH claim ends that claim by --cancel's conditional write. Returns the operation, or None after a no-op."""
    verdict, why = start(distribution)
    if verdict == "no":
        raise Refused(f"{why}; nothing was changed")
    op = route.acquire(direction, bound, run.by, run.clock())
    run.out(f"operation {op.ident} ({direction}) holds edge#route")
    try:
        verdict, why = start(distribution)
    except stops() as bad:
        verdict, why = "no", f"its start could not be read under the claim ({bad})"
    if verdict == "noop":
        done(run, op, ("claimed",))
        run.out(f"DONE (nothing to move): {why}")
        return None
    if verdict == "no":
        route.change(op, "cancelled", run.clock(), ("claimed",))
        kept = "; the inhibitor its acquisition set stays SET (no cancel clears it): make setup-edge ARGS=\"--to-alb --rehearsal\" at a quiet alb clears it" if "rehearsal" in bound else ""
        raise Refused(f"{why}; operation {op.ident} held no handoff and no request group: its claim is cancelled, nothing else was changed{kept}")
    return op


def alb_start(distribution):
    """--to-alb's start, read only: ("noop", why) at a quiet alb with the alb shape, Deployed; ("no", why) without an
    owner; ("go", None) otherwise."""
    state, r = read_owner()
    if state is None:
        return "no", "no owner is active: " + ("" if route.profile().rehearsal is not None else "the legacy make setup-edge ARGS=--back, or ") + no_owner_way("new")
    shape, status, _ = edge(distribution)
    if quiet_alb(state, r) and (shape, status) == ("alb", "Deployed"):
        return "noop", "already at the load balancer: the owner is at a quiet alb and the distribution reads the alb shape, Deployed"
    return "go", None


# --- --to-alb, --retry, --without-owner (contract sections 8, 8a, 9) ----------------------------------------------

def to_alb(run, op, distribution):
    run.resume = f"{instruct('--to-alb --id ' + op.ident, op)}"
    phase = op.item["phase"]
    if phase == "claimed":                                  # resumed right after its acquisition
        verdict, why = alb_start(distribution)
        if verdict == "noop":
            return finish(run, op, distribution, why, ("claimed",))
        if verdict == "no":
            route.change(op, "cancelled", run.clock(), ("claimed",))
            raise Refused(f"{why}; operation {op.ident} held no handoff and no request group: its claim is cancelled")
        route.change(op, "alb", run.clock(), ("claimed",))
    elif phase == "origin":                                 # adopted as the compensating leg, keeping every handoff's identity
        adopt_origin(run, op, distribution)                 # v .5: its open request toward the origin settled in its own leg first
        run.out(f"operation {op.ident} (--to-origin) is adopted as its return leg")
        route.change(op, "alb", run.clock(), ("origin",))
    elif phase == "returned-without-owner":                 # its recovery (section 9), once the owner can act
        blocked = blocked_now()
        if blocked:
            raise run.pending(f"the edge is at the load balancer; the app's recovery is still blocked by: {blocked}")
        route.change(op, "alb", run.clock(), ("returned-without-owner",))
    elif phase != "alb":
        raise Refused(f"operation {op.ident} is {phase}: it is finished")
    return alb_leg(run, op, distribution)


def direction_of(group):
    """The shape a request group asked for ("origin", "alb" or "other"), read from its stored artifact, its digest
    verified."""
    first = group["members"][0]
    try:
        data = Path(first["artifact"]).read_bytes()
    except OSError:
        raise Refused(f"the stored request {first['artifact']} cannot be read; nothing is sent") from None
    if hashlib.sha256(data).hexdigest() != first["digest"]:
        raise Refused(f"the stored request {first['artifact']} is not the one recorded (its digest differs); nothing is sent")
    try:
        return route.dist_shape(json.loads(data))          # by the binding's profile (v .6)
    except ValueError:
        return "other"


def origin_before_send(distribution, D, g, e):
    """--to-origin's check before every send toward the origin shape (section 6), for the direct (D, g, e): the token the
    owner offers now for that same direct (a replacement token included), validated by the preflight."""
    def before_send():
        token = route.preflight_origin(distribution)
        if (token["seq"], token["gen"], token["epoch"]) != (D, g, e):
            raise Refused(f"the owner's token is of the direct {token['seq']} (generation {token['gen']}), not of {D}; nothing is sent")
    return before_send


def open_toward_origin(op):
    return [grp for grp in route.groups_of(op.item.get("groups")) if not route.settled_group(grp) and direction_of(grp) == "origin"]


def adopt_origin(run, op, distribution):
    """Contract section 4 (v .5), before an adopting phase write: an open request group toward the origin shape is settled
    in its own leg, only by its STORED request sent again under --to-origin's preflight for the original direct; when that
    preflight does not hold, PENDING: the operation stays in its origin leg, and --to-origin --id and --to-alb --id remain
    the ways on. The return's wanted alb shape is never taken for that group's closure."""
    if not open_toward_origin(op):
        return
    direct = last(op, "direct")
    if direct is None:
        raise Refused(f"operation {op.ident} holds an open request toward the origin shape without a delivered direct; nothing was changed: "
                      + instruct("--route-status", op))
    check = origin_before_send(distribution, direct["seq"], direct["gen"], direct["epoch"])

    def before_send():
        try:
            check()
        except stops() as bad:
            raise run.pending(f"operation {op.ident} holds an unresolved request toward the origin shape, and --to-origin's preflight for the direct "
                              f"{direct['seq']} does not hold now ({bad}): it stays in its origin leg; {instruct('--to-origin --id ' + op.ident, op)} "
                              f"or {instruct('--to-alb --id ' + op.ident, op)}") from None
    run.out(f"operation {op.ident} first settles its open request toward the origin shape, in its own leg")
    cloudfront(run, op, distribution, "origin", before_send, settle_only=True)


def alb_preflight(op, manual=False):
    """The check before a send toward the alb shape (section 6): with recorded approval (--without-owner) none of
    the owner's; otherwise the CURRENT witness of the operation's leave with its name, or the pass waits."""
    if manual:
        return None

    def check():
        leave = last(op, "leave")
        if leave is None:
            raise Wait("no request toward the alb shape is sent before the owner's witness, and the leave is not delivered yet")
        why = witness_now(leave["seq"])
        if why:
            raise Wait(f"the witness of the leave {leave['seq']} is not current: {why}")
    return check


def witness_now(L):
    """Why the owner's witness of the leave L is not CURRENT now, its name included; None when it is."""
    state, r = read_owner()
    if state is None:
        return "no owner is active"
    why = route.witness_problem(state, L)
    if why is None:
        why = route.name_current(r["left"]["name"], r["left"]["address"])
        why = why and f"its name: {why}"
    return why


def decide(op, L, gL, e):
    """Section 8, step 4, for a probe: ("quiet" | "witness" | "halted" | "hidden" | "gone", what), or None with what is
    read. The latch, the fence and a refusal are each read from the owner's state, never inferred."""
    try:
        state, r = read_owner()
    except stops() as bad:
        return None, f"the owner's state could not be read ({bad}); the watch goes on"
    if state is None:
        return ("gone", "no owner is active"), ""
    retry = last(op, "retry")
    if retry is not None and r["retry_seen"] < retry["seq"]:
        return None, f"the owner has not read the retry {retry['seq']} yet: {said(state, r)}"
    decision = route.leave_decision(state, L, gL, e)
    if decision in ("quiet", "halted"):
        return (decision, halted(state, r, retry) if decision == "halted" else None), ""
    if decision == "latched":
        why = witness_now(L)
        if why is None:
            return ("witness", None), ""
        return None, f"the leave {L} is latched and its way up runs ({why}): {said(state, r)}"
    if decision == "unknown":
        return None, f"the owner is halted under the leave {L} with an operation's outcome unknown: it waits for that outcome; no retry is offered"
    later = latest_intent()
    if later is not None and later > L and r["leave_seen"] < L:
        return ("hidden", f"the owner has not read the leave {L}, and the intent {later} was written after it before the owner read it: "
                          "the leave is not seen while that later intent stands"), ""
    return None, f"the owner has not decided on the leave {L} yet: {said(state, r)}"


def halted(state, r, retry):
    halt, leaving = r["halt"], r["leaving"] or {}
    text = f"the owner halted under its leave: {halt['kind']}" + (f" (count {halt['count']})" if "count" in halt else "") + f" of {halt['op']}: {state.get('why')}"
    if retry is not None and r["retry_seen"] >= retry["seq"] and leaving.get("retry", 0) < retry["seq"]:
        text = f"the owner refused the retry {retry['seq']}; " + text
    return text


def alb_leg(run, op, distribution, manual=False):
    """Section 8 from step 1a, for an operation of this machine in phase alb (the return leg): its handoffs resolved and
    its open request groups settled first; then a delivered back read first (step 1a, v .5: done, accepted and watched,
    or refused); without one, or after a refused one, the leave (the ORIGINAL L once one was delivered), the owner's
    decision on it, the request group to the alb shape and a back, which step 1a then watches to back_done."""
    run.resume = f"{instruct('--to-alb --id ' + op.ident, op)}"
    settle(run, op, ("leave", "back", "retry"))
    cloudfront(run, op, distribution, "alb", alb_preflight(op, manual), settle_only=True)
    refused = None
    while True:
        back = last(op, "back")
        if back is not None and back["seq"] != refused:      # step 1a: the furthest stage delivered, before any decision on L
            kind, what = run.until(f"the owner's answer to the back {back['seq']}", lambda: back_state(back))
            if kind == "done":
                def unmoved():
                    raise Refused(f"back_done {back['seq']} is there and the distribution does not read the alb shape: nothing is sent after a back; "
                                  + instruct("--route-status", op))
                cloudfront(run, op, distribution, "alb", unmoved)    # every group closed and the alb shape Deployed, in one reading
                return finish(run, op, distribution, f"back_done {back['seq']}: the route is back at the load balancer", ("alb",))
            if kind == "gone":
                raise Refused(f"{what}; {no_owner_way(op.ident, op)}")
            if kind == "elsewhere":
                raise run.pending(what)
            run.out(what)                                    # refused: the witness of L again, then a fresh back
            refused = back["seq"]
        if leave_and_back(run, op, distribution, manual):
            return 0


def leave_and_back(run, op, distribution, manual):
    """Section 8, steps 3 to 7, one pass: the leave (the ORIGINAL L once delivered), the owner's decision on it, the
    request group to the alb shape and, with the witness read again right before it, a back. True when the operation
    ended (the fence at a quiet alb), False when step 1a is next (a back was delivered) or the pass goes on."""
    leave = last(op, "leave")
    if leave is None:
        state, r = read_owner()
        if state is None:
            raise Refused(f"no owner is active to take the leave; {no_owner_way(op.ident, op)}")
        deliver(run, op, "leave", state["epoch"], r["route_gen"])
        leave = last(op, "leave")
    L, gL, e = leave["seq"], leave["gen"], leave["epoch"]
    while True:
        kind, what = run.until(f"the owner's decision on the leave {L}", lambda: decide(op, L, gL, e))
        if kind == "gone":
            raise Refused(f"no owner is active; {no_owner_way(op.ident, op)}")
        if kind == "hidden":
            raise run.pending(what)
        if kind == "halted":
            run.resume = f"{instruct('--to-alb --retry --id ' + op.ident, op)}"
            raise run.pending(what)
        if kind == "quiet":                                   # the fence holds and nothing was routed: the edge stays, or goes, to alb
            def still_quiet():
                state, _ = read_owner()
                if state is None or route.leave_decision(state, L, gL, e) != "quiet":
                    raise Wait(f"the owner is no longer at the quiet alb that saw the leave {L}")
            cloudfront(run, op, distribution, "alb", still_quiet)
            finish(run, op, distribution, f"the owner saw the leave {L} at a quiet alb (nothing was routed) and the distribution reads the alb shape", ("alb",))
            return True
        cloudfront(run, op, distribution, "alb", alb_preflight(op, manual))
        again = decide(op, L, gL, e)[0]                       # the witness read again right before the back (section 8, step 6)
        if not again or again[0] != "witness":
            continue
        state, r = read_owner()
        deliver(run, op, "back", e, r["route_gen"], leave=L)
        return False


def back_state(B):
    """Section 8, step 1a (v .5), for a probe: what the owner made of the delivered back B, every check by B's OWN epoch,
    generation and leave: ("done" | "refused" | "gone" | "elsewhere", what), or None with what is read (accepted with its
    way back running, or not read yet: watched). back_done is history: the present state is reported apart from it."""
    try:
        state, r = read_owner()
    except stops() as bad:
        return None, f"the owner's state could not be read ({bad}); the watch goes on"
    if state is None:
        return ("gone", f"no owner is active, and the back {B['seq']} was delivered"), ""
    if state.get("epoch") != B["epoch"]:
        return ("elsewhere", f"the owner is of the epoch {state.get('epoch')}, not the back {B['seq']}'s {B['epoch']}: {said(state, r)}"), ""
    done, leaving = r["back_done"], r["leaving"] or {}
    if done and (done["seq"], done["epoch"], done["gen"]) == (B["seq"], B["epoch"], B["gen"] + 1) and done["gen"] == r["route_gen"]:
        return ("done", None), ""
    if r["back_seen"] >= B["seq"] and r["route"] == "leaving" and (leaving.get("seq"), leaving.get("gen")) == (B["leave"], B["gen"]):
        return ("refused", f"the owner refused the back {B['seq']}: its witness was not current when it read it; the witness again, then a fresh back"), ""
    if r["back_seen"] >= B["seq"] and r["route"] == "alb" and r["route_gen"] == B["gen"] + 1:
        return None, f"the back {B['seq']} is accepted and its way back runs (back_seen alone is no recovery): {said(state, r)}"
    if r["back_seen"] >= B["seq"]:
        return ("elsewhere", f"the owner read the back {B['seq']} and is neither on its way back nor still leaving for its leave: {said(state, r)}"), ""
    return None, f"the owner has not read the back {B['seq']} yet: {said(state, r)}"


def retry_problem(state, r, L, gL, e):
    """Section 6's preflight of --retry: phase halted with a halt; route leaving whose `leaving` names L at gL + 1 and
    epoch e; route_work the leave's pin; no goal; no current witness. Why not, or None."""
    leaving = r["leaving"] or {}
    if state.get("phase") != "halted" or not r["halt"]:
        return "the owner is not halted by a definitive end"
    if r["route"] != "leaving" or (leaving.get("seq"), leaving.get("gen"), leaving.get("epoch")) != (L, gL + 1, e):
        return f"the owner's route is not leaving for the leave {L} of generation {gL + 1}"
    if r["route_work"] != {"purpose": "leave", "seq": L, "gen": gL + 1, "epoch": e}:
        return "the owner's route work is not the leave's own pin"
    if state.get("goal"):
        return "the owner has a goal"
    if route.witness_problem(state, L) is None:
        return "the owner's witness of the leave is current"
    return None


def retry_leg(run, op, distribution):
    """Section 8a: another try after a definitive halt, in the SAME operation: an interrupted retry is the SAME R; R' only
    after the owner TOOK R and a new halt names it, or refused R while the halt it was for stands."""
    run.resume = f"{instruct('--to-alb --retry --id ' + op.ident, op)}"
    if op.item["phase"] != "alb":
        raise Refused(f"operation {op.ident} is {op.item['phase']}: --retry is for a return leg (phase alb) whose leave latched; nothing was written")
    if any(logical.get("kind") == "back" for logical in route.pending_handoffs(op)):
        # section 12.7, v .10: its retry was taken and the return had frozen its back. This leg never sends a back, so stopping
        # on it would print a command that cannot settle it: the ordinary return of the same operation settles it as it was.
        run.out(f"operation {op.ident} holds an undelivered back of its return: the retry goes on through the return, which settles it as it was")
        return alb_leg(run, op, distribution)
    settle(run, op, ("leave", "retry"))
    leave = last(op, "leave")
    if leave is None:
        raise Refused(f"operation {op.ident} holds no delivered leave: --retry has nothing to retry; nothing was written")
    L, gL, e = leave["seq"], leave["gen"], leave["epoch"]
    state, r = read_owner()
    if state is None:
        raise Refused("no owner is active; nothing was written")
    R, leaving, halt = last(op, "retry"), r["leaving"] or {}, r["halt"]
    halted_now = state.get("phase") == "halted" and bool(halt)
    if R is not None and r["retry_seen"] < R["seq"]:
        run.out(f"the retry {R['seq']} is delivered and not read yet")
    elif R is not None and leaving.get("retry") == R["seq"] and not (halted_now and halt["after"] == R["seq"]):
        run.out(f"the owner took the retry {R['seq']}; its way up runs")
    else:
        why = retry_problem(state, r, L, gL, e)
        if why is None and R is not None:
            took = leaving.get("retry") == R["seq"] and halt["after"] == R["seq"]
            refused = r["retry_seen"] >= R["seq"] and leaving.get("retry", 0) < R["seq"] and halt["after"] == leaving.get("retry")
            if not (took or refused):
                why = f"the retry {R['seq']} is neither taken with a new halt after it nor refused while its halt stands"
        if why:
            raise Refused(f"--retry: {why}; nothing was written ({said(state, r)})")
        deliver(run, op, "retry", e, r["route_gen"], leave=L)
    return alb_leg(run, op, distribution)


def without_owner(run, ident, approved, bound, distribution):
    """Section 9: the manual return leg, with approval named by the operation's id (`new` only when no record is
    held) and recorded before any effect; the edge to the alb shape with every barrier of the request groups; then the
    phase returned-without-owner, PENDING: no back, no success. Its recovery is --to-alb --id <id> once the owner can act."""
    blocked = blocked_now()
    if blocked is None:
        how = "--to-alb" + ("" if ident == "new" else f" --id {ident}")
        raise Refused(f"the owner can take the leave now: make setup-edge ARGS=\"{how}\"; nothing was changed")
    op = route.acquire("alb without the owner", bound, run.by, run.clock()) if ident == "new" else route.resume(ident, bound)
    run.resume = f"{instruct('--to-alb --id ' + op.ident, op)} once the owner can act"
    approval = {"reference": approved, "at": run.clock(), "by": run.by, "blocked": blocked}
    op.record.add(what="approval", **approval)                  # before any effect: what the manual leg rests on
    phase = op.item["phase"]
    if phase not in ("claimed", "origin", "alb", "returned-without-owner"):
        raise Refused(f"operation {op.ident} is {phase}: it is finished")
    if open_toward_origin(op):                                  # v .5, section 4: never sent again without an owner to prove its token
        def never():
            raise run.pending(f"the edge reads the alb shape while a request toward the origin shape is unresolved (operation {op.ident}): it is not "
                              "sent again without an owner to prove its token, and no returned-without-owner is written until it is settled")
        cloudfront(run, op, distribution, "origin", never, settle_only=True)     # its closure observed only (another ETag, or every member refused)
    route.change(op, "alb", run.clock(), (phase,), approval=approval)
    cloudfront(run, op, distribution, "alb", alb_preflight(op, manual=True))
    route.change(op, "returned-without-owner", run.clock(), ("alb",))
    raise Pending(f"the edge is back at the load balancer (the alb shape, Deployed); no back was written and nothing says the app recovered: "
                  f"its recovery is blocked by: {blocked}. Once the owner can act: {instruct('--to-alb --id ' + op.ident, op)}")
