"""REQ-594 step 6 part 5: the edge tool's route commands. make setup-edge ARGS="--to-origin [--id <id>] | --to-alb [--id <id>]
| --to-alb --retry --id <id> | --to-alb --without-owner <id|new> --approved '<reference>' | --cancel <id> | --route-status".
Their contract is the step 6 edge route design (v .4), sections 7 to 10, with its code
design v3 (section 7). This module is the command line and --to-origin's leg (section 7); the frame every command runs in
and the return leg (sections 8, 8a, 9) are edge_executor.py's, and the pieces both use are edge_route.py's. Read those
first.

Every command but --route-status is an executor: this machine's edge lock first, before any record is read, kept until
the process ends; the run's binding; a fresh acquisition, or the operation named by --id, resumed only on this machine
with the same binding; then edge_executor's passes.
Exit 0: done. 1: refused, or not readable (the text says what stands). 2: PENDING (the operation stands).
One reading beside the contract's words: a token that cannot be validated NOW (the served
check, the name) ends the run PENDING with both ways on named; the compensating leg runs when the token is definitively
not the direct's: the route left prepared, or the token is of another direct, generation or epoch (section 7, step 4).
"""
import importlib.util
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


x = _load("edge_executor_for_commands", HERE / "edge_executor.py")    # ONE executor, and through it ONE edge_route
route, shapes, edge_check = x.route, x.shapes, x.edge_check
Refused, Unreadable, Busy, Pending, Run = x.Refused, x.Unreadable, x.Busy, x.Pending, x.Run
read_owner, said, edge, last, stops, can_take_direct = x.read_owner, x.said, x.edge, x.last, x.stops, x.can_take_direct
deliver, settle, cloudfront, finish, present, begin = x.deliver, x.settle, x.cloudfront, x.finish, x.present, x.begin
USAGE = ("usage: make setup-edge ARGS=\"--to-origin [--id <id>] | --to-alb [--id <id>] | --to-alb --retry --id <id> | "
         "--to-alb --without-owner <id|new> --approved '<who approved, when, where>' | --cancel <id> | --route-status\"")


def origin_start(distribution):
    """--to-origin's start, read only: ("noop", why) when the owner is committed to route direct and the distribution
    reads the origin shape, Deployed; ("go", None) when the owner can take a direct and the distribution reads the alb
    shape, Deployed; ("no", why) otherwise."""
    state, r = read_owner()
    shape, status, _ = edge(distribution)
    if state is not None and state.get("phase") == "awake" and r["route"] == "direct" and r["route_work"] is None and (shape, status) == ("origin", "Deployed"):
        return "noop", "already at the origin: the owner is committed to route direct and the distribution reads the origin shape, Deployed"
    why = can_take_direct(state, r)
    if why:
        return "no", why
    if (shape, status) != ("alb", "Deployed"):
        return "no", f"the distribution reads the {shape} shape, {status}, not the alb shape, Deployed"
    return "go", None


# --- --to-origin (contract section 7) ----------------------------------------------------------------------------

def to_origin(run, op, distribution):
    run.resume = f"make setup-edge ARGS=\"--to-origin --id {op.ident}\""
    if op.item["phase"] == "claimed":                       # resumed right after its acquisition
        verdict, why = origin_start(distribution)
        if verdict == "noop":
            return finish(run, op, distribution, why, ("claimed",))
        if verdict == "no":
            route.change(op, "cancelled", run.clock(), ("claimed",))
            raise Refused(f"{why}; operation {op.ident} held no handoff and no request group: its claim is cancelled")
        route.change(op, "origin", run.clock(), ("claimed",))
    if op.item["phase"] in ("alb", "returned-without-owner"):
        raise Refused(f"operation {op.ident} is on its return leg ({op.item['phase']}): make setup-edge ARGS=\"--to-alb --id {op.ident}\"")
    if op.item["phase"] != "origin":
        raise Refused(f"operation {op.ident} is {op.item['phase']}: it is finished")
    settle(run, op, ("direct", "commit"))
    direct = last(op, "direct")
    if direct is None:
        def able():
            try:
                state, r = read_owner()
            except stops() as bad:
                return None, f"the owner's state could not be read ({bad}); the watch goes on"
            why = can_take_direct(state, r)
            return ((state, r) if why is None else None), why
        state, r = run.until("the owner able to take a direct", able)
        deliver(run, op, "direct", state["epoch"], r["route_gen"])
        direct = last(op, "direct")
    D, g, e = direct["seq"], direct["gen"], direct["epoch"]
    shape, status, _ = edge(distribution)
    still_open = [grp for grp in route.groups_of(op.item.get("groups")) if not route.settled_group(grp)]
    if (shape, status) != ("origin", "Deployed") or still_open:
        got = run.until(f"the owner's token of the direct {D}", lambda: token_of(D, g, e))
        if got[0] == "compensate":
            return compensate(run, op, distribution, got[1])

        def before_send():                                   # section 6, in its order, before every send (a replay included)
            token = route.preflight_origin(distribution)
            if (token["seq"], token["gen"], token["epoch"]) != (D, g, e):
                raise Refused(f"the owner's token is of the direct {token['seq']} (generation {token['gen']}), not of {D}; nothing is sent")
        cloudfront(run, op, distribution, "origin", before_send)
    return commit_leg(run, op, distribution, D, g, e)


def token_of(D, g, e):
    """A probe: ("token", token) once an awake owner offers the token of (D, g, e) with no route work; ("compensate", why)
    once the owner saw D and neither takes nor holds it; otherwise None and what is read."""
    try:
        state, r = read_owner()
    except stops() as bad:
        return None, f"the owner's state could not be read ({bad}); the watch goes on"
    if state is None:
        return ("compensate", "no owner is active"), ""
    t, work = r["prepared"], r["route_work"]
    if state.get("phase") == "awake" and r["route"] == "prepared" and work is None and t and (t["seq"], t["gen"], t["epoch"]) == (D, g, e):
        return ("token", t), ""
    if r["direct_seen"] >= D and not (work and work["seq"] == D and work["purpose"] in ("prepare", "reprepare")) and not (t and t["seq"] == D):
        done = (state.get("done") or [{}])[-1] if isinstance(state.get("done"), list) else {}
        return ("compensate", f"the owner saw the direct {D} and does not take it (its last entry: {done.get('what')}, {done.get('why')})"), ""
    return None, f"the owner prepares the direct {D}: {said(state, r)}"


def validate(token):
    """The token's fresh validation before its commit (section 6): offered by an awake owner at route prepared for its
    bound process (token_problem), unchanged, a FRESH served-certificate check that saw its task and address, and the
    name live for it. Why not, or None."""
    _, state = route.owner_state()
    why = route.token_problem(state)
    if why or state["prepared"] != token:
        return why or "the owner's token changed"
    seen = {}
    try:
        route.origin_.served_.check(seen=seen)
    except stops() as bad:
        return f"the served-certificate check: {bad}"
    if (seen.get("task"), seen.get("address")) != (token["task"], token["address"]):
        return f"the served-certificate check read the task {seen.get('task')} at {seen.get('address')}, not the token's"
    return route.name_current(token["name"], token["address"])


def commit_leg(run, op, distribution, D, g, e):
    """Section 7, steps 4 to 6: the token read again before its commit, a fresh commit for a new valid token after the
    previous one is settled, and done at route direct with the token's generation, at awake."""
    def probe():
        try:
            state, r = read_owner()
        except stops() as bad:
            return None, f"the owner's state could not be read ({bad}); the watch goes on"
        if state is None:
            return ("compensate", "no owner is active"), ""
        c, t, work = last(op, "commit"), r["prepared"], r["route_work"]
        if c is not None and (r["commit_seen"] < c["seq"] or (work and work["purpose"] == "commit" and work["seq"] == c["seq"])):
            return None, f"the owner takes the commit {c['seq']}: {said(state, r)}"
        if r["route"] == "direct":
            if state.get("phase") == "awake" and work is None and t and (t["gen"], t["epoch"]) == (g, e):
                return ("done", None), ""
            return None, f"the route is direct; the owner settles: {said(state, r)}"
        if r["route"] != "prepared":
            return ("compensate", f"the route is {r['route']}, no longer prepared"), ""
        if work is not None or t is None or state.get("phase") != "awake":
            return None, f"the owner prepares its token again: {said(state, r)}"
        if (t["seq"], t["gen"], t["epoch"]) != (D, g, e):
            return ("compensate", f"the owner's token is of the direct {t['seq']}, generation {t['gen']}, epoch {t['epoch']}, not of {D}, {g}, {e}"), ""
        if c is not None and c["token"] == t:
            return ("stuck", f"the owner saw the commit {c['seq']} for its own token and did not take it: {said(state, r)}"), ""
        return ("commit", t), ""
    while True:
        kind, what = run.until(f"the commit of the direct {D}", probe)
        if kind == "done":
            return finish(run, op, distribution, "the route is direct and the distribution reads the origin shape: --to-origin is complete", ("origin",))
        if kind == "compensate":
            return compensate(run, op, distribution, what)
        if kind == "stuck":
            raise Refused(f"{what}; the operation stands: make setup-edge ARGS=--route-status")
        why = validate(what)
        if why:
            raise run.pending(f"the owner's token of the direct {D} cannot be validated now: {why}. The distribution reads the origin shape "
                              f"and the route stays prepared (nothing sleeps); to return instead: make setup-edge ARGS=\"--to-alb --id {op.ident}\"")
        deliver(run, op, "commit", e, g, token=what)


def compensate(run, op, distribution, why):
    """Section 7, step 4: the SAME record moves to the return leg (phase alb names the leg, not a reading of CloudFront)
    and runs section 8 from wherever it stands; --to-origin has not completed, so the run ends 1 when that leg is done."""
    run.out(f"--to-origin does not complete: {why}. The same operation returns the route to the load balancer (the compensating leg)")
    route.change(op, "alb", run.clock(), ("origin",))
    x.alb_leg(run, op, distribution)
    run.out("--to-origin did NOT complete: its compensating leg returned the route to the load balancer")
    return 1


# --- the command line ----------------------------------------------------------------------------------------------

def caller():
    answer = route.aws_.asked("the caller", "sts", "get-caller-identity")
    arn = answer.get("Arn") if isinstance(answer, dict) else None
    if not (isinstance(arn, str) and arn.startswith("arn:")):
        raise Refused("the caller could not be read; nothing was changed")
    return arn


def parse(argv):
    """The command's exact form, or ValueError."""
    a = list(argv)
    if a == ["--route-status"]:
        return {"command": "status"}
    if len(a) == 2 and a[0] == "--cancel":
        return {"command": "cancel", "id": a[1]}
    if a[:1] == ["--to-origin"] and (len(a) == 1 or (len(a) == 3 and a[1] == "--id")):
        return {"command": "to-origin", "id": a[2] if len(a) == 3 else None}
    rest = a[1:]
    if a[:1] == ["--to-alb"]:
        if not rest:
            return {"command": "to-alb", "id": None}
        if len(rest) == 2 and rest[0] == "--id":
            return {"command": "to-alb", "id": rest[1]}
        if len(rest) == 3 and rest[:2] == ["--retry", "--id"]:
            return {"command": "retry", "id": rest[2]}
        if len(rest) == 4 and rest[0] == "--without-owner" and rest[2] == "--approved" and rest[3].strip():
            return {"command": "without-owner", "id": rest[1], "approved": rest[3].strip()}
    raise ValueError("unknown arguments")


def main(argv, run=None):
    try:
        form = parse(argv)
    except ValueError:
        route.say(USAGE)
        return 1
    if form["command"] == "status":
        return route.route_status()
    out = run.out if run else route.say
    try:
        fd = route.take_lock()                                 # before any record is read
    except Busy as busy:
        out(f"REFUSED: {busy}")
        return 1
    try:
        bound = route.binding()
        run = run or Run(caller())
        distribution, command, ident = bound["distribution"], form["command"], form.get("id")
        if command == "cancel":
            route.cancel(ident, bound, run.clock())
            out(f"CANCELLED: operation {ident} (it held no handoff and no request group)")
            return 0
        if command == "without-owner":
            return x.without_owner(run, ident, form["approved"], bound, distribution)
        if ident is None:
            op = begin(run, "origin" if command == "to-origin" else "alb", origin_start if command == "to-origin" else x.alb_start, distribution, bound)
            if op is None:
                present(run, distribution)
                return 0
        else:
            op = route.resume(ident, bound)
        if command == "to-origin":
            return to_origin(run, op, distribution)
        if command == "retry":
            return x.retry_leg(run, op, distribution)
        return x.to_alb(run, op, distribution)
    except Pending as pending:
        out(f"PENDING: {pending}")
        return 2
    except stops() as bad:
        out(f"{'UNREADABLE' if isinstance(bad, Unreadable) else 'REFUSED'}: {bad}")
        return 1
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
