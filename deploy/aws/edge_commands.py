"""REQ-594 step 6 part 5: the edge tool's route commands. make setup-edge ARGS="--to-origin [--id <id>] | --to-alb [--id <id>]
| --to-alb --retry --id <id> | --to-alb --without-owner <id|new> --approved '<reference>' | --cancel <id> | --route-status".
Their contract is the step 6 edge route design (v .5), sections 7 to 10, with its code
design v3 (section 7). This module is the command line and --to-origin's leg (section 7); the frame every command runs in
and the return leg (sections 8, 8a, 9) are edge_executor.py's, and the pieces both use are edge_route.py's. Read those
first.

Every command but --route-status is an executor: this machine's edge lock first, before any record is read, kept until
the process ends; the run's binding; a fresh acquisition, or the operation named by --id, resumed only on this machine
with the same binding; then edge_executor's passes.
Exit 0: done. 1: refused, or not readable (the text says what stands). 2: PENDING (the operation stands).
Section 7, step 4 (v .5): a token that cannot be validated NOW (the served check, the name, its bound) ends the run
PENDING, saying the owner as read again after the check; the compensating leg runs when the token is definitively not
the direct's: the route left prepared, or the token is of another direct, generation or epoch.
"""
import contextlib
import importlib.util
import json
import os
import re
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
         "--to-alb --without-owner <id|new> --approved '<who approved, when, where>' | --cancel <id> | --route-status\"; "
         "--rehearsal at the end binds the throwaway of make edge-fixture ARGS=\"--create --rehearsal\" (not with --without-owner)")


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
    if route.profile().rehearsal is None:                   # v .6, section 7 step 1: production waits for a rehearsal's clear
        held = route.inhibitor()
        if held is not None and held["inhibit"]:
            return "no", (f"sleeps are inhibited by the rehearsal of run {held['run']} (operation {held['operation']}): production's --to-origin waits "
                          "until make setup-edge ARGS=\"--to-alb --rehearsal\" clears it at a quiet alb")
    elif not x.quiet_alb(state, r):                         # section 12.3: a rehearsal begins only at a quiet alb
        return "no", f"a rehearsal begins only at the owner's quiet alb: {said(state, r)}"
    if (shape, status) != ("alb", "Deployed"):
        return "no", f"the distribution reads the {shape} shape, {status}, not the alb shape, Deployed"
    return "go", None


# --- --to-origin (contract section 7) ----------------------------------------------------------------------------

def to_origin(run, op, distribution):
    run.resume = f"{x.instruct('--to-origin --id ' + op.ident, op)}"
    if op.item["phase"] == "claimed":                       # resumed right after its acquisition
        verdict, why = origin_start(distribution)
        if verdict == "noop":
            return finish(run, op, distribution, why, ("claimed",))
        if verdict == "no":
            route.change(op, "cancelled", run.clock(), ("claimed",))
            raise Refused(f"{why}; operation {op.ident} held no handoff and no request group: its claim is cancelled")
        route.change(op, "origin", run.clock(), ("claimed",))
    if op.item["phase"] in ("alb", "returned-without-owner"):
        raise Refused(f"operation {op.ident} is on its return leg ({op.item['phase']}): {x.instruct('--to-alb --id ' + op.ident, op)}")
    if op.item["phase"] != "origin":
        raise Refused(f"operation {op.ident} is {op.item['phase']}: it is finished")
    try:
        settle(run, op, ("direct", "commit"))
    except Unreadable as unsure:                            # section 12.7: while a rehearsal's delivery is uncertain the run is PENDING
        if route.profile().rehearsal is None:
            raise
        raise run.pending(f"a handoff of the rehearsal stays without a known outcome ({unsure}); its frozen transaction is kept") from None
    direct = last(op, "direct")
    if direct is None:
        def able():
            try:
                state, r = read_owner()
            except stops() as bad:
                return None, f"the owner's state could not be read ({bad}); the watch goes on"
            why, seq = can_take_direct(state, r), None
            if why is None and route.profile().rehearsal is not None:     # section 12.3, the order: D only at a quiet alb, no unseen sleep
                why = None if x.quiet_alb(state, r) else f"a rehearsal's direct goes only to the owner's quiet alb: {said(state, r)}"
                if why is None:
                    why, seq = route.unseen_sleep(state, run.clock())     # with the intent#live sequence of that same read (section 12.7)
            return ((state, r, seq) if why is None else None), why
        tied = route.profile().rehearsal is not None
        deadline = run.steady() + x.WATCH_SECONDS                         # ONE deadline over every re-admission of this run (section 12.7),
        with (route.bound(deadline, run.steady, "the rehearsal's direct with its admission") if tied else contextlib.nullcontext()):
            while True:                                                   # held over the admission AND the direct's sends: no new direct after it
                state, r, seq = run.until("the owner able to take a direct", able, seconds=max(0, round(deadline - run.steady())))
                try:
                    deliver(run, op, "direct", state["epoch"], r["route_gen"], at_seq=seq)  # a rehearsal's: tied to the sequence just judged
                    break
                except route.Moved as moved:                              # another intent landed after the admission: read it all again
                    run.out(str(moved))
                except Unreadable as unsure:
                    if not tied:
                        raise
                    raise run.pending(f"the rehearsal's direct stays without a known outcome ({unsure}); its frozen transaction is kept and is "
                                      "settled first by the resume") from None
        direct = last(op, "direct")
    D, g, e = direct["seq"], direct["gen"], direct["epoch"]
    shape, status, _ = edge(distribution)
    still_open = [grp for grp in route.groups_of(op.item.get("groups")) if not route.settled_group(grp)]
    if (shape, status) != ("origin", "Deployed") or still_open:
        got = run.until(f"the owner's token of the direct {D}", lambda: token_of(D, g, e))
        if got[0] == "compensate":
            return compensate(run, op, distribution, got[1])
        cloudfront(run, op, distribution, "origin", x.origin_before_send(distribution, D, g, e))    # section 6 before every send, a replay included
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
        route.origin_.served_.check(seen=seen, guard=route.bounded)       # every call of it within the bound (v .5)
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
            raise Refused(f"{what}; the operation stands: {x.instruct('--route-status', op)}")
        with run.bounded(x.WATCH_SECONDS, f"the validation of the token of the direct {D}"):
            try:
                why = validate(what)
            except route.Bound as passed:
                why = f"its validation did not complete ({passed})"
            if why:                                        # section 7, step 4 (v .5): PENDING, and the owner as read AFTER the check
                try:
                    state, r = read_owner()
                    now = f"the owner, read again after the check: {said(state, r)}"
                except route.Bound:
                    now = "the owner was not read again after the check (its bound passed)"
                except stops() as bad:
                    now = f"the owner could not be read again after the check ({bad})"
                raise run.pending(f"the owner's token of the direct {D} cannot be validated now: {why}. {now}. The distribution was moved to "
                                  f"the origin shape and this token is not committed; to return instead: {x.instruct('--to-alb --id ' + op.ident, op)}")
        deliver(run, op, "commit", e, g, token=what)


def compensate(run, op, distribution, why):
    """Section 7, step 4: the SAME record moves to the return leg (phase alb names the leg, not a reading of CloudFront)
    and runs section 8 from wherever it stands; --to-origin has not completed, so the run ends 1 when that leg is done."""
    run.out(f"--to-origin does not complete: {why}. The same operation returns the route to the load balancer (the compensating leg)")
    x.adopt_origin(run, op, distribution)                  # v .5, section 4: an open request toward the origin settled in its own leg first
    route.change(op, "alb", run.clock(), ("origin",))
    x.alb_leg(run, op, distribution)
    run.out("--to-origin did NOT complete: its compensating leg returned the route to the load balancer")
    return 1


# --- the held paths: setup-edge.sh's build, --without-wake and --back, and edge-check's (contract section 2) ---------

def selector(path):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", path or ""):
        raise Refused(f"{path!r} is no held path's name; nothing was changed")
    return route.STATE / f"hold-{path}.id"


def hold(path, bound, by, now):
    """--hold <path>: this path's unfinished held record, named by its selector, or a fresh one (acquired, phase held).
    Another operation holding edge#route refuses: it is never adopted. Returns the id."""
    sel = selector(path)
    try:
        ident = sel.read_text().strip()
    except FileNotFoundError:
        ident = None
    if ident:
        _, item = route.coordinator()
        if item is not None and item["id"] == ident and item["phase"] == "held":
            route.resume(ident, bound)                     # this machine's and this binding's, or refused
            return ident
    op = route.acquire(f"held: {path}", bound, by, now)
    route.change(op, "held", now, ("claimed",))
    route.durable_folder(route.STATE)
    part = sel.with_name(f"{sel.name}.{os.getpid()}.part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(op.ident.encode())
        while view:                                        # a short write goes on
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(part, sel)                                  # the selector names the new record atomically, and durably
    route._fsync_folder(route.STATE)
    return op.ident


def held_update(ident, distribution, etag, path, bound, now):
    """--held-update: a held path's update of the distribution as an attempt of its record (section 2; design v3).
    Its open group is settled first: another ETag closes it; the configuration it asked, at the same ETag, waits; its
    source at the same ETag sends its STORED request again ("replayed", never the file given now). Otherwise the file's
    configuration is stored and sent once, against the ETag it was checked at. ("accepted" | "replayed" | "pending" |
    "refused" | "unknown", detail)."""
    op = route.resume(ident, bound)
    if op.item["phase"] != "held" or distribution != bound["distribution"]:
        raise Refused(f"operation {ident} is not a held path's of the distribution {distribution}; nothing was sent")
    try:
        config = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        raise Refused(f"{path} does not read as a configuration; nothing was sent") from None
    status, current, live = edge_check.read(distribution)
    for group in route.groups_of(op.item.get("groups")):
        if route.settled_group(group):
            continue
        if current != group["etag"]:
            route.note_group(op, {"kind": "closed", "etag": group["etag"], "why": f"another ETag read: {current}", "at": now}, now)
            continue
        first, fingerprint = group["members"][0], shapes.fingerprint(live)
        if fingerprint == first["target"]:
            return "pending", f"what its group asked is there at ETag {current} while a request of it is unresolved: it waits"
        if fingerprint != first["source"]:
            raise Refused(f"the distribution at ETag {current} is neither its open group's source nor what that group asked; nothing is sent")
        outcome, detail = route.attempt(op, distribution, current, route.next_member(op, current), first["source"], first["target"], first["artifact"], first["digest"], now)
        return ("replayed" if outcome == "accepted" else outcome), detail
    if current != etag:
        return "refused", f"the distribution's ETag is {current}, not {etag}, at which its configuration was checked"
    n = route.next_member(op, etag)                         # above every member and every artifact a crash left (v .5)
    stored, digest = route.store(op, etag, n, config)
    return route.attempt(op, distribution, etag, n, shapes.fingerprint(live), shapes.fingerprint(config), stored, digest, now)


def release_held(ident, bound, now):
    """--release: a held path's record only; its open groups closed first where the distribution reads another ETag;
    refused while any stays open (section 2)."""
    op = route.resume(ident, bound)
    if op.item["phase"] == "held":
        _, current, _ = edge_check.read(bound["distribution"])
        for group in route.groups_of(op.item.get("groups")):
            if not route.settled_group(group) and current != group["etag"]:
                route.note_group(op, {"kind": "closed", "etag": group["etag"], "why": f"another ETag read: {current}", "at": now}, now)
    return route.release(ident, bound, now)


def back_guard(distribution):
    """The legacy DNS --back (section 2): with an active owner only when the owner is quiet at alb and the distribution
    reads the alb shape, Deployed; without an active owner its own checks apply. Why not, or None."""
    state, r = read_owner()
    if state is None:
        return None
    shape, status, _ = edge(distribution)
    if x.quiet_alb(state, r) and (shape, status) == ("alb", "Deployed"):
        return None
    return (f"the owner is active ({said(state, r)}) and the distribution reads the {shape} shape, {status}: the legacy --back runs only "
            "with the owner quiet at alb and the alb shape Deployed; make setup-edge ARGS=--to-alb")


def held(form, run):
    """The held paths' forms, under the shell's own edge lock on fd 9. Only --release may also be asked on its own (make
    setup-edge ARGS="--release <id>", after a held path stopped before its release): it then takes the lock itself."""
    command, own = form["command"], None
    try:
        route.held_lock(9)
    except Busy:
        if command != "release":
            raise
        own = route.take_lock()
    try:
        return held_form(form, run, command)
    finally:
        if own is not None:
            os.close(own)


def held_form(form, run, command):
    bound = route.binding()
    if command == "hold":
        print(hold(form["path"], bound, run.by, run.clock()), flush=True)
        return 0
    if command == "held-update":
        outcome, detail = held_update(form["id"], form["distribution"], form["etag"], form["file"], bound, run.clock())
        print(outcome, flush=True)
        run.out(f"{outcome}: {detail}")
        return 0 if outcome == "accepted" else 2
    if command == "release":
        release_held(form["id"], bound, run.clock())
        run.out(f"released: operation {form['id']}")
        return 0
    why = back_guard(bound["distribution"])
    if why:
        raise Refused(why)
    return 0


# --- the command line ----------------------------------------------------------------------------------------------

def caller():
    answer = route.aws_.asked("the caller", "sts", "get-caller-identity")
    arn = answer.get("Arn") if isinstance(answer, dict) else None
    if not (isinstance(arn, str) and arn.startswith("arn:")):
        raise Refused("the caller could not be read; nothing was changed")
    return arn


def parse(argv):
    """The command's exact form, or ValueError. A trailing --rehearsal (v .6, section 12.2) binds the run to the
    throwaway: with --to-origin, --to-alb (--id, --retry), --route-status and --cancel; never with --without-owner."""
    a = list(argv)
    if a[-1:] == ["--rehearsal"]:
        form = parse(a[:-1])
        if form["command"] not in ("status", "cancel", "to-origin", "to-alb", "retry"):
            raise ValueError("--rehearsal goes with --to-origin, --to-alb, --to-alb --retry, --route-status and --cancel only")
        return dict(form, rehearsal=True)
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
    held = {"--hold": ("hold", ["path"]), "--held-update": ("held-update", ["id", "distribution", "etag", "file"]),
            "--release": ("release", ["id"]), "--back-guard": ("back-guard", []), "--shape-of": ("shape-of", ["file"])}
    if a[:1] and a[0] in held and len(rest) == len(held[a[0]][1]):
        command, names = held[a[0]]
        return dict(zip(names, rest), command=command)
    raise ValueError("unknown arguments")


def main(argv, run=None):
    try:
        form = parse(argv)
    except ValueError:
        route.say(USAGE)
        return 1
    if form["command"] == "status":
        return route.route_status(rehearsal=True) if form.get("rehearsal") else route.route_status()
    if form["command"] == "shape-of":                         # read only: the shape of a configuration file
        try:
            print(shapes.classify(json.loads(Path(form["file"]).read_text())))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            print("other")
        return 0
    if form["command"] in ("hold", "held-update", "release", "back-guard"):    # setup-edge.sh's helpers: under ITS lock
        say = run.out if run else (lambda text: print(text, file=sys.stderr, flush=True))
        try:
            return held(form, run or Run(caller(), out=say))
        except stops() as bad:
            say(f"{'UNREADABLE' if isinstance(bad, Unreadable) else 'REFUSED'}: {bad}")
            return 1
    out = run.out if run else route.say
    try:
        fd = route.take_lock()                                 # before any record is read
    except Busy as busy:
        out(f"REFUSED: {busy}")
        return 1
    try:
        bound = route.binding(rehearsal=True) if form.get("rehearsal") else route.binding()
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
    except route.Bound as passed:                             # a bound outside the stages that say what they wait for
        out(f"PENDING: {passed}" + (f"; resume: {run.resume}" if run and run.resume else ""))
        return 2
    except stops() as bad:
        out(f"{'UNREADABLE' if isinstance(bad, Unreadable) else 'REFUSED'}: {bad}")
        return 1
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
